# Changelog

## 1.44.2

- **An alert's picture is never from before the alert.** At 18:17 on 2026-12-22, after dark, a push
  showed a daylight picture of the Amazon van from 16:50. The alert was tied to an 88-minute-old track,
  and an event's snapshot is the best frame of the track's whole life. When the alert's object has been
  followed since well before the review and its picture is older than the review, the push now shows the
  camera's current frame, then the review's own GIF; it names no detection, so the long-press panel and
  the AI description can't bring the old one back. A newly seen object behaves as before, with no extra read.
- **Same rule for "arrived / left" and lingering alerts.** A truck parked since daylight that leaves at
  night shows the moment it left. (The wrong "Amazon" name itself is fixed in Frigate's review rule.)
- New test: `tests/test_picture_time.py` (the 18:17 alert, replayed).

## 1.44.1

- **The alert shows the person at the door, not whoever opened the review.** A Frigate review lists
  every object on the camera while it was open. At 13:55 on 2026-12-06 the doorbell review began
  with the Amazon driver on the far sidewalk (no zone) and became an alert when he reached the porch;
  the push's picture, and the description follow-up's GIF and sentence, came from the far-sidewalk
  track ("someone across the street", labelled Front Door). The bridge now remembers each object's
  zones from `frigate/events` and takes the alert's picture and description only from objects in
  the review's zones (cameras without zones, or zones not yet known, behave as before).
- **A description arriving after the final push no longer undoes it.** If the final already carried
  Frigate's review story it is skipped; otherwise it keeps the final's review-window GIF instead of
  swapping the alert-time clip back in.
- New test: `tests/test_alert_subject.py` (the 13:55 review, replayed).

## 1.44.0

- **"Baby monitor has no sound" is a health alert.** The Owlet bridge now reports its own health
  (`/api/health`: is the picture flowing, is the camera's own sound arriving or is silence being
  filled in, how many readers the audio feed has). The watchdog asks it every minute. Three minutes
  with the picture up and the camera's sound missing (or the audio pump down, or two readers
  splitting the feed) pushes "⚠️ Baby monitor has no sound"; it says when the sound is back. If the
  bridge can't be asked, nothing is claimed. `OWLET_HEALTH_URL=off` disables it.

## 1.43.4

- **A camera that is live but not recording restarts its own stream.** Cause of the 26-minute gap,
  reproduced with Frigate's own ffmpeg arguments: when a stream advertises an audio track that is
  silent at the moment ffmpeg connects (the Owlet bridge's audio), the recording output waits for a
  first audio frame forever while detection runs; nothing is saved and nothing is logged. After 3
  minutes live with nothing saved, the bridge now turns that camera off and on again over MQTT
  (`frigate/<camera>/enabled/set`; about 11 s without that camera), at most every 5 minutes, until it
  records. The 10-minute "isn't recording" alert stays as the backstop.

## 1.43.3

- **"Live but not recording" is now a health alert.** For every camera Frigate records around the clock,
  the watchdog checks each minute that something was saved in the last 5 minutes. Ten minutes with a
  live picture and nothing saved pushes "⚠️ <camera> isn't recording"; it says when saving resumes.
  (2026-12-02: Ryleigh's room saved nothing for 26 minutes after a Frigate restart, with no error.)

## 1.43.2

- **A visit card with no token still comes down.** When a card is due to end and the phone never sent
  its token, the relay sends that phone one silent push (`la_end`: the visit, the goodbye, when to
  dismiss) and the app (build 323+) ends its own card. The 3-minute wait and the give-up are unchanged.

## 1.43.1

- **A car driving out is no longer named after a parked one.** A track with no plate took a home
  vehicle's name as soon as its box overlapped that vehicle's remembered spot, moving or not. On
  2026-12-02 Taylor's Jeep left and the phones got "Grandma's Tesla left". It now has to be parked in
  the spot (stationary, half the spot or more) to be taken for that vehicle.
- **A vehicle that left unseen stops being "home".** When a plated vehicle parks in the spot another one
  is still listed in, the other is marked away quietly (the Tesla had been "home" for a day after it left).

## 1.43.0

- **Per-phone keys.** One pairing code, built into the app, was the only thing between the internet and
  the siren, the door speaker, disarm and snooze. Each phone now gets its own key
  (`POST /v1/device/enroll`, once; rotated only by presenting the current one), kept in the phone's
  Keychain, sent as `X-Device-Key`, stored here as a hash, and resettable or removable per phone on the
  admin Devices page. A phone whose push token changes keeps its key (it presents it on register).
- **`require_device_key`** (add-on option, default off). Off: nothing changes for callers, and calls that
  arrive without a key are counted on the Devices page. On: every `/v1` call from outside needs a valid
  key (the same-machine bridge is exempt), and a phone registering for the first time waits for
  Approve on the Devices page and gets no alerts until then.

## 1.42.0

- **System health watchdog.** A security system that breaks goes quiet, which looks like a calm day.
  Every minute the bridge checks that Frigate answers, every camera is delivering frames and the alert
  feed (MQTT) is connected. A camera down 5 minutes, or Frigate / the feed down 3 minutes, pushes one
  time-sensitive alert to every phone (cameras that drop together share one message), a reminder
  every 6 hours while it lasts, and an all-clear with how long it was out. Logic in `health.py`.

## 1.41.0

- **The app's Alert Cooldown now applies to pushes.** The relay never had one, so the setting only
  ever gated local notifications (which aren't used once Instant Push is on). Each phone's synced
  prefs carry `camera_cooldowns` + `default_cooldown` (app build 314+); a NEW review alert on a camera
  that phone was alerted for less than its cooldown ago is skipped. Follow-ups, a re-post of the same
  review, and smart alerts always pass. Fail-open.
- **A house-mode change no longer holds up alerts.** The bridge posted it on the MQTT thread and the
  relay answers only after pushing it to every phone; with APNs slow, alerts and doorbell rings waited
  10-20 s. Now one worker thread posts modes in order.

## 1.40.0 — security

- **Only the household's pairing code registers a phone or sends an alert.** Any code used to register
  a phone, and `/v1/notify` only checked that a phone existed under the code, so anyone on the
  internet could push to a made-up household and, through the Live Activity hook, rewrite the real
  visit card. With `PAIRING_CODE` set, `/v1/register` and `/v1/notify` now answer 403 to any other code.
- **`GET /v1/mode` requires the code by default** (`REQUIRE_MODE_CODE`, now on): it reported home/away,
  who set it and the camera roster to anyone. The bridge sends the code now; every app build in the
  house already did.
- **The pairing code is blanked out of the access log** (`pairing_code=***`): GETs carry it in the URL,
  and the log printed every URL.
- A new camera's alert during a long visit (a review still open past 20 min) updates the card instead
  of starting a second one.

## 1.39.2

- **A long visit under one review really stays up.** One review sends one alert, so nothing moved
  `last_alert` and the 20-minute backstop still ended its card mid-visit. While a review is open the
  backstop is an hour (`OPEN_CAP`), and the card keeps being refreshed until then, at priority 10.

## 1.39.1

Audit fixes for the visit Live Activity:
- **One card per visit, even when two cameras alert together.** A phone's card is changed by one thing
  at a time (start, update, name, end, refresh); two simultaneous alerts started two cards.
- **A late "ended" report can't wipe the current visit.** The app (build 310+) names the visit whose
  card ended (`ended_visit`); with only a token, it must match; an older app's anonymous report never
  deletes a channel card or one whose token hasn't arrived.
- **Long visits stay fresh.** A visit that goes on under one review sends nothing new, so its card went
  stale at 20 min and the phone ended it with someone still there; the sweeper now moves it on.
- **Ends that keep failing stop after 30 tries**, and a broadcast channel APNs refuses is forgotten so
  the next card falls back to a token.
- `push_names` writes back only its own facts, so a presence or final during its push isn't undone.

## 1.39.0

- **Live Activities on broadcast channels, when the app has the Broadcast capability.** Each phone
  gets its own APNs broadcast channel (made on first use, kept in config `la_channel:<env>:<device>`,
  storing the latest message for an offline phone). The card subscribes to it at start
  (`input-push-channel`), and updates and the end go out on it: no token from the phone is needed, so
  a phone that never wakes the app in the background still clears. Until the capability is on, Apple
  answers `BroadcastFeatureNotEnabled`, the relay logs it, falls back to per-activity tokens and asks
  again an hour later, so turning the capability on in the developer portal switches it over by
  itself. `la_broadcast` = `off` forces tokens.

## 1.38.1

- **A name learned mid-visit reaches the card.** Changes are compared with what the phone is showing,
  not with what was stored (the presence hook stores a name first), and a name that arrives on a push
  dedup kept off the phones is sent to the card on its own.
- **A visit is held up only by its own cameras.** Someone on a camera the visit never touched (kids in
  the backyard during a doorbell visit, or a camera that phone mutes) no longer keeps the card up; a
  delivered alert on a new camera still extends the visit as before.

## 1.38.0

- **One Live Activity per visit.** The card follows whoever it is around the house instead of one
  card per camera: the camera they're on now (and the zone, when Frigate names one), the cameras they
  came through ("Front Driveway → Doorbell"), and when they arrived, so the card counts up by itself.
  Pushes go out only when something on the card changes (camera, name, zone), plus a refresh before
  it could go stale.
- **Who it is.** Frigate's face and car names ("Grandma", "Taylors_Jeep" → "Taylor's Jeep"), a plate
  from the app's registry, delivery companies ("Amazon van", "UPS driver"). Names learned on any stage
  (the final too) stick to the visit. A car Frigate recognises starts a card; a stranger's car doesn't.
- **A goodbye.** When everyone has left, the end push says who left and either Frigate's AI line (when
  the final carries one) or how long they stayed and where they went, for 12 seconds, then the card
  goes. `title`/`body` always carry finished words, so older apps show names and goodbyes too.
- Finals match on the review id alone; presence on any camera keeps the visit up. Token reports for the
  camera an activity started on land on the visit. 1.37.0 per-camera rows drain as before.

## 1.37.0

- **Live Activities stay up only while someone is there.** Each activity keeps the camera's open
  reviews; when the last one's final arrives (Frigate saw them leave) it ends 15 s later and leaves
  the Lock Screen at once. A person coming back within those seconds calls the end off. Finals and
  person alerts count even when the push itself is suppressed (disarm, snooze, dedup). Backstop: 20
  minutes after the camera's last person alert, final or not (was a flat 5 minutes after the alert,
  however long anyone stayed).
- **The end actually lands.** It goes out at APNs priority 10, not 5: at 5 iOS may hold it for hours
  on a locked, idle phone (one stayed up 2 hours). The start now carries `input-push-token: 1` so
  iOS 18+ gives the activity the update token needed to end it. An activity whose token hasn't come
  yet is kept for 3 minutes so a late token can still end it, instead of being forgotten at once.
- A phone reporting an ended activity no longer wipes a newer one on the same camera
  (`ended_token`, or a fresh-alert guard for older apps). Every start, token, end and give-up is
  logged with the phone's token prefix.

## 1.36.1

- **Property Radar: a save from an older app keeps the house's spot.** A phone that doesn't know
  about `home` yet (build 298) no longer wipes the corrected spot when it saves a face's adult/child
  setting or a default view.

## 1.36.0

- **Property Radar: the house's own spot.** Saved calibrations keep `home` (`lat`/`lon`), set by
  dragging the house pin onto the right roof in setup: Home Assistant's `zone.home` and street
  addresses are often a house or two off. Every phone then centres on the corrected spot.

## 1.35.0

- **Property Radar: cameras placed straight on the map.** Saved calibrations keep each camera's
  placed lens: `heading` (degrees clockwise from north), `fov` (how wide it sees, 20–200°), `aim`
  (how far out the middle of its picture meets the ground, 1–150 m) and an `icon` (an SF Symbol
  name). The saved map `view` can carry a `pitch` (0–85°) so every phone opens the 3D view at the
  same tilt. Out-of-range values are dropped.

## 1.34.0

- **Property Radar: phone tracking removed.** `GET /v1/radar` no longer reads Bermuda phone areas or
  returns `people`: the radar now identifies people from the cameras alone (faces, and adult/child
  from their measured height). It still returns the house's coordinates (`zone.home`, now cached for
  a minute) so the map opens on the house.
- Saved calibrations keep two new things: each camera's `mount` (where it hangs on the map and how
  high, 0.5–15 m, default 2.7 m), which the app needs to measure people's height and draw the camera
  in 3D, and a `faces` map marking each Frigate face name as `adult` or `child`. The old per-camera
  `area` (used only for Bermuda) is dropped.

## 1.33.0

- **New: Property Radar sync** (`GET`/`POST /v1/radar`). The ApexSight app draws a top-down map of
  the property with live dots for people, cars and dogs. One phone calibrates each camera (points in
  the camera picture matched to points on the map); every paired phone reads the same calibration,
  so nobody else has to set it up. Last write wins; saves are size-capped (64 KB) and cleaned (only
  real camera names, in-frame image points and plausible coordinates are kept).
- `GET /v1/radar` also returns the house's coordinates (Home Assistant `zone.home`) so the map opens
  on the house, and where each Bermuda-tracked phone is (sensors with Bermuda's device class ending
  `_area`), so a person on a camera can be labelled with whose phone is in that area. Both are read
  from Home Assistant at request time (cached 5 s), never stored or logged, and only returned to a
  paired phone: the stored calibration and the coordinates are the house's location.

## 1.32.0

- **New: steer the Tapo C246D telephoto lenses from the app.** Each C246D is a fixed wide lens plus
  a pan/tilt telephoto lens (`Backyard_PTZ`, `Living_Room_PTZ` in Frigate). Frigate can only nudge
  them four ways at one speed and can't aim at a point (they lack ONVIF's field-of-view relative
  move), so the relay now speaks ONVIF to the camera itself under `/v1/ptz`:
  - **Analog joystick** (`POST /v1/ptz/<cam>/move`): any direction, any speed, behind a 1.2 s
    dead-man lease. A held stick re-sends its velocity; if the phone goes quiet the lens stops.
  - **Tap-to-aim** (`POST /v1/ptz/<cam>/aim`): tap a point on the wide lens and the tele centres
    on it. Measured on the real backyard camera: within about 1.5 % of the frame.
  - **Where it's looking** (`GET /v1/ptz/<cam>/state`): the tele's position as a box on the wide
    lens, plus the camera's saved spots.
  - **Saved spots**: create, go to and delete camera presets.
- Aiming uses a per-camera calibration measured 2026-11-25: the tele stepped through a grid,
  located inside the wide picture by template matching, then fitted. Re-measure if a camera moves.
- The camera login is never stored: it's read from the camera's `onvif:` block in Frigate's raw
  config over the LAN API. Camera names are an allowlist; every route is pairing-gated. Joystick
  updates have their own roomier rate limit (900/min) so a long pan isn't cut off.

## 1.31.2

- **Fix: Frigate reloaded its settings every 10 minutes for nothing.** The bridge's self-heal
  heartbeat re-published the house-mode profile every 10 minutes even when Frigate already had it
  active, and every activation makes Frigate rebuild its config and re-probe camera streams (26
  "Profile 'home' activated" lines in a row in Frigate's log). The heartbeat now reads
  `/api/profiles` first and only publishes when the active profile differs. A mode change still
  publishes at once, and a failed read still publishes, so self-healing is unchanged.

## 1.31.1

Hardening pass on 1.31.0. No new features.

- **Fix: a second smart alert in the same review was swallowed.** The push log keyed smart alerts
  on (review, kind). Several smart alerts can share one Frigate review: two cars pulling in
  together are one review, and a parked car's arrival and its departure hours later are one long
  event. Frigate's `/api/review/event/<id>` returns the same review for both (measured on this
  install: one car event appears in two reviews hours apart). So the second car's arrival, or the
  departure, was dropped as "already sent". Smart alerts are now logged by their own collapse id. A
  smart alert with no review (a pickup nobody was reviewed for) is now logged too, so a retry after
  one phone's transient failure no longer re-buzzes the phones that already got it.
- **Fix: an alert could be lost to a relay restart.** The push log claims a phone before the
  APNs send. A relay that died between the claim and the send (an add-on restart or update
  mid-alert) left the claim behind, and every retry of that alert then read "already sent". Claims
  now carry a state: `sending:<boot>` until APNs accepts, then `sent`. A claim left `sending` by an
  earlier boot, or stuck for over 2 minutes, is taken over. Existing rows migrate as `sent`.
- **Fix: success was reported for a send still in flight elsewhere.** When the bridge's 10 s POST
  timed out and it retried, the retry found the first send's claim and returned 200. If that first
  send then failed, nobody retried, and the alert was lost. The retry now gets a 503 for a phone
  whose send is still in flight, so it retries again, by which time the send has either been
  delivered or released.
- **Fix: the AI description could be overwritten by its own alert.** The description record is
  written when the alert is built, before its POST confirms, so the description could reach the
  phone first. The plain alert then replaced it through the shared collapse id, and because only one
  description is sent per review, the AI sentence was gone for good. The bridge now holds a
  description until its review's alert is confirmed, for at most 45 s.
- **Fix: the description forward blocked the MQTT loop.** It ran on paho's network thread, with up to
  ~33 s of retries. That stalled everything behind it, doorbell rings included. It now runs on a
  worker thread.
- **Fix: one malformed MQTT message dropped the connection.** paho re-raises callback exceptions out
  of `loop_forever`. A JSON `null`, or an `after` that isn't an object, therefore cost the 10 s
  reconnect pause, and every alert published during that pause was lost (QoS 0). `on_message` now
  catches and logs.
- **Fix (smart alerts): a lost package `end` message disabled that spot for good.** The open track
  kept the spot "occupied", so no pickup was ever considered there again, and the spot was never
  pruned. Package tracks that have been quiet for 10 minutes are now checked against Frigate every
  5 minutes (one GET per box, read-only). If a track has ended, its end is replayed. A track the
  bridge has forgotten no longer pins its spot.
- **Fix (smart alerts): one odd `/api/config` stopped every watcher.** `refresh_config` ran
  unguarded at the top of each tick. An exception there skipped every pickup, departure and linger
  decision, every 5 s. It is now guarded and retried once a minute.
- **Fix (smart alerts): the vehicle state is now serialized under the lock.** Without it, a
  concurrent MQTT update could raise "dictionary changed size during iteration" and the save was
  lost.
- **Fix (summaries): no stale catch-up recap.** The evening catch-up now covers only the day just
  before today. Before this, re-enabling a recap that had been off for days sent a "Your Day" at
  once, built from the last 24 h and filed under the old date. A multi-day outage did the same.
- **Fix (summaries): table pruning no longer depends on the summary succeeding.** A summary that
  raised every minute skipped the hourly prune of `recap_events` and `push_log`.

## 1.31.0

**Daily summaries.** The evening recap is written as sentences ("Brandon and Taylor came by. UPS
and Amazon came by with deliveries. Chico was out 5 times.") with no emoji title, and opens Your Day
(`apex://recap`). New morning brief at a chosen time ("Overnight: Someone at the Side Gate at
1:12 AM. Also 2 cars." / "A quiet night. Nothing came by."), from 9 PM to the send time, opening the
Activity feed; sent only within three hours of its time. `/v1/recap` takes `morning_enabled`,
`morning_hour` and `morning_minute`. Before this the app never actually synced the recap schedule.

**Fix: one activity, one alert.** In build 291, a single driveway review (two dogs and a person)
reached the phone as four alerting banners: `[alert]`, `[description]` twice, then `[final]`.

- **Root cause of the double description.** The bridge stored the AI follow-up record under
  every detection id of the review, and its once-only guard was keyed per object. Each object
  Frigate described therefore produced its own `description` forward. It is now keyed by review: one
  description per review.
- **Follow-ups replace the alert silently.** Every follow-up (description, final, any later phase)
  goes out with the review id as `apns-collapse-id` (the same id the alert uses, and enforced even if
  the bridge omits it), `interruption-level: passive`, no sound and no badge. The better title,
  summary and media still replace the banner in Notification Center and the long-press view.
  **Behaviour change:** an AI-escalated final (`threat_level` ≥ 1) no longer re-alerts. The rating
  still rides in the payload and the title's dot.
- **Persistent per-review, per-phone push log** (new `push_log` table, pruned after 2 days):
  - the same phase is never sent twice for one review (covers a bridge retry, a re-forward or a
    relay restart);
  - a follow-up identical to what the phone already shows is skipped;
  - a failed send releases its claim, so the bridge's retry reaches only the phone that missed it,
    instead of re-buzzing all of them;
  - a follow-up to a phone whose alert never landed is passive, never that phone's first buzz.
- Follow-ups never start or update a Live Activity.
- App side (NotificationService): converting a carrier alert into a Communication notification keeps
  the push's interruption level and thread, so a passive replacement stays passive and in place.
- New test: `tests/test_one_alert_per_activity.py` replays alert → description → description → final.

**Smart alerts: package pickup, vehicles home/away, and lingering.** Three new watchers in the bridge
(`smart_alerts.py`, copied next to `/bridge.py`), fed by Frigate's `frigate/events` stream. Every push
goes through `/v1/notify`, so the household gate, per-device mutes, quiet hours and triggers all apply.

- **Package picked up.** A package is watched once Frigate has called it *stationary* for
  `package_min_dwell_seconds` (30, or 10 just after a carrier visit). A box being carried up the
  walk never arms it. A pickup is considered only when the package track ends with a person on that
  camera; a box can't leave by itself, so an end with nobody there is detector flicker. The pickup
  is confirmed once everyone has left and the spot has stayed empty for `package_confirm_seconds`
  (120) with no new package track there. With `package_image_check` on, the package's region in the
  current frame must also no longer look like the package (ffmpeg crop plus normalized
  correlation). Frigate only re-detects a still box when something moves near it, so on a real
  afternoon one box produced about 15 tracks and sat untouched through gaps of up to 11 minutes.
  The push reads "Alex picked up the package" for a recognised face (refreshed from Frigate at
  confirm time), or "Someone took the package" otherwise, which is time-sensitive. It carries a
  preview GIF of the moment and the person's snapshot.
- **Vehicles.** Known vehicles are the keys of Frigate's `lpr.known_plates`, never the plate text.
  Identity carries across the two driveway cameras by start time, and forward to a re-started
  unlabelled track parked in the vehicle's spot.
  - Arrival: came in from outside the home zones, then parked (or ended) inside them.
  - Departure: left the home zones after Frigate counted a real position change, confirmed for
    `vehicle_depart_confirm_seconds` (60). It is cancelled if any camera still sees the vehicle
    parked. A parked box jittering across the LPR camera's zone line is not a departure.
  - Tracks first seen hours after they started (an add-on restart) update the state silently.
  - Pushes read "Sam's Truck arrived home" or "Sam's Truck left".
  - New `GET /v1/vehicles?pairing_code=` (pairing-gated) returns each vehicle's status, since and
    last change.
- **Lingering.** An unknown person, or an unknown car that drove in during this track, staying in a
  watched zone past `linger_person_seconds` (90) or `linger_car_seconds` (300). The push is
  time-sensitive and sent once per object; the fired set is persisted. Before firing, the event is
  re-read from Frigate: it must still be open and still unrecognised.
  - At most one push per camera every 10 minutes, since Frigate double-tracks one visitor.
  - No push for a person on the driveway cameras right after a household vehicle came or went.
  - A car in a household vehicle's usual spot is not "unknown", because its plate is often unread.
  - Defaults are `doorbell:side_walk,doorbell:porch,Front_Driveway:driveway:car`, where an optional
    `:person` or `:car` limits an entry. Side_Gate and driveway people are opt-in: a replayed week
    showed the dog and residents.
- **Relay.** `/v1/notify` takes `kind` and `time_sensitive`. A `kind` push skips the style
  re-render, the duplicate-review dedup (both read and write) and the Live Activity. Its label is
  synthetic (`package_pickup`, `vehicle_presence`, `loitering`), so the app's per-object toggle
  mutes each kind without touching "person"/"car". APNs payloads now also carry `detection_id` and
  `kind`, which lets the long-press view follow the subject. Additive: older apps ignore the new
  keys.
- New options, all optional with defaults: `smart_package_alerts`, `package_confirm_seconds`,
  `package_min_dwell_seconds`, `package_image_check`, `smart_vehicle_alerts`, `vehicle_cameras`,
  `vehicle_home_zones`, `vehicle_depart_confirm_seconds`, `smart_linger_alerts`,
  `linger_person_seconds`, `linger_car_seconds`, `linger_zones`.
- New tests: `test_package_pickup.py`, `test_vehicles.py`, `test_lingering.py`,
  `test_notify_kind.py` (shared fakes in `tests/smart_harness.py`).

## 1.30.2

**No more "Person-Verified" in alerts.** A recognised object (`person-verified`, `car-verified`)
now reads as the object ("Brandon · Person"), and the duplicate it produced alongside the plain label is
dropped. The emoji lookup uses the plain label too.

## 1.30.1

**Delivery alerts can show the carrier's logo.** Alert pushes now carry every detected label as
`labels` (alongside the existing first-label `label`), so the app's notification extension can see
"ups" in `["car", "ups"]` and present the alert with the carrier's logo. Additive.

## 1.30.0

**Live Activities for people on camera.** When a person alert is delivered to a phone that has Live
Activities on (app build 287+), the relay starts a Live Activity for that camera with the phone's
ActivityKit push-to-start token — or, if one is already showing for that camera, updates it with the
activity's own token. A sweeper ends it 5 minutes after the camera's last person alert; every push
carries a stale-date so a relay restart can't leave a "current" card behind. New pairing-code-gated
endpoints: `POST /v1/liveactivity/register` (push-to-start token; empty = off) and
`POST /v1/liveactivity/activity` (per-camera update token; empty = ended). Only phones that just
received the alert get one, so every mute, snooze and per-device gate still applies. Additive: no
existing route changed; phones that never register see no difference.

## 1.29.3

**Christmas soundboard taps flip the door panel too.** `PANEL_SCREEN_FOR_SLUG` maps the Santa
clips the same way 1.29.2 mapped the Halloween ones: `xmas-no-soliciting` -> NOT TODAY,
`xmas-be-right-there` / `-leave-package` / `-thanks-delivery` -> their message screens,
`xmas-merry-christmas` -> the panel's new Merry Christmas screen, `xmas-ho-ho-ho` -> its Santa
surprise screen. `xmas-ring-*` is deliberately NOT mapped (the panel owns its ring takeover); the
test now rejects any `-ring-` slug. No schema or option changes.

## 1.29.2

**Halloween soundboard taps flip the door panel too.** `PANEL_SCREEN_FOR_SLUG` now maps the
Halloween clips, so one tap in the app's soundboard (or an HA say button) gives screen + voice,
exactly like the normal clips: `halloween-no-soliciting` → NOT TODAY, `halloween-be-right-there` /
`-leave-package` / `-thanks-delivery` → their message screens, `halloween-trick-or-treat` and
`halloween-candy-bowl` → the new trick-or-treat screen, `halloween-scare` → the new scare screen.
`halloween-ring-*` is deliberately NOT mapped: those play on a doorbell ring, and the panel owns
its ring takeover. A screen button that doesn't exist yet makes the best-effort press a no-op. New
`tests/test_panel_screen_map.py` pins the map and fails if a ring clip is ever added. No schema or
option changes.

## 1.29.1

**Fix: 1.29.0 refused to start.** The new optional `frigate_api_url` shipped with an empty default
and a `url?` schema, and Supervisor rejects an empty string as "expected a URL", so the add-on
stayed stopped after the update. It is no longer in the defaults, and its schema is `str?`.

## 1.29.0

**The follow-up push finally carries what it was built to carry: the AI story, this review's GIF,
and the pinned still.** Two bugs stacked. Ship them together (plus the crop change below, which
has to land on both sides in the same version).

- **The bridge's Frigate reads all got 401.** They went to `frigate_base_url`, the public,
  login-gated hostname, with no auth. This is the same trap as the 1.27.1 talk-live fix. The event's
  best frame, the recordings probe and the AI review story therefore never arrived. Every
  follow-up push waited out the whole 25 s story poll, and then some. The GIF window never centred,
  so long reviews got the full-window GIF. Server-side reads now go to Frigate's LAN API,
  `http://<frigate_rtsp_host>:5000` (or the new optional `frigate_api_url`, for a Frigate whose API
  is elsewhere). URLs that go to the phones stay on `frigate_base_url`. With both empty the reads
  still go to the public URL and 401, and the bridge warns about it at startup and on the first
  failed read. Unlike before, that no longer means a full-window GIF: when the event can't be read
  (401, 404, timeout, no `snapshot_frame_time`) the GIF now centres on the review's `thumb_time`,
  so it stays ~20 s. A 401/403 on the story no longer polls out the full wait. The last poll
  sleep no longer overruns the deadline. The event is fetched once instead of twice.
- **`/v1/notify` re-rendered the final push and overwrote the bridge's values.** The AI headline
  and summary, the review-window GIF and the pinned still were all replaced with the renderer's.
  The final stage now keeps the bridge's values, via `_merge_final`. Style still picks GIF or still
  (`finalGif`), and any field the bridge left empty keeps the rendered value. The instant alert is
  unchanged.
- **Behaviour change to expect:** a trusted AI rating of level 1 or above now actually reaches the
  phones, so those follow-ups arrive time-sensitive (level 2 also audible). This had never happened
  in production. Final follow-ups are no longer compared by the duplicate-review check and never
  re-stamp its clock: a non-silent final used to, so a distinct visit a few minutes after an
  AI-rated alert was dropped as a duplicate. A silent final whose own alert was suppressed as a
  duplicate is now dropped too (it had nothing to replace, so it landed as a second notification);
  an AI-escalated one still goes out.
- **Correction to 1.16.1 / 1.18.0:** Frigate 0.18 caps the event `preview.gif` at 20 s from the
  *event's* start. It does not span the whole event lifetime. The real defect was that on a
  re-linked long-lived track the event started long before the review (about 50 min early on 2 of
  20 measured alerts), so that GIF showed none of the alert.
- **The instant alert's crop is requested at `quality=70`**, in `render.py` and `bridge.py`, which
  stay byte-identical because the phone's media cache keys on the exact URL. The crop is 43–46%
  smaller on every camera (doorbell 196 → 112 KB), so the lock-screen picture lands sooner on
  cellular. Frigate's stored snapshots stay at quality 90.
- **APNs connection kept warm.** httpx dropped the idle HTTP/2 connection after 5 s, so every ring
  and alert (usually minutes apart) paid a cold TCP+TLS handshake: about 108–141 ms, against 33 ms
  warm. Keepalive is now 10 min. The read timeout is 5 s, and one immediate retry covers a
  kept-alive socket that died while idle. Timeouts are not retried in the relay. Doorbell rings and
  alert fan-out now go to every phone at once instead of one after another.
- Tests: new `tests/test_final_merge.py`, `tests/test_frigate_lan_reads.py` and `tests/test_dedup.py`,
  `thumb_time` fallback checks in `test_gif_window.py`, plus fan-out and
  retry checks added to `test_apns.py` and `test_ring_log.py`.

## 1.28.1

**Adding a doorbell preset no longer plays it at the door.** `/v1/doorbell/clip` takes a new
`play` form field (default `1`). With `play=0` it only saves the preset, and it requires
`save_as`. App build 271 sends `play=0` from Settings → Doorbell Talkback (Record and Import),
so the "Add" section no longer speaks through the front-door speaker. That included recordings
made by accident while scrolling.

## 1.28.0

**Secrets out of the repo, and pairing-code rotation without downtime.**

- The driveway deterrent webhook IDs are no longer hard-coded. This repo is public and the ID is
  the only secret on an HA webhook, so they now come from new options (`webhook_cop_lights`,
  `webhook_siren`, `webhook_voice`, `webhook_lights_siren`, `webhook_deterrent`). An action with
  no ID answers 503 instead of firing. Mark the HA webhook triggers **local only**: the relay
  calls them through the Supervisor proxy, which counts as local.
- New `legacy_pairing_codes` option (comma-separated). A retired code is accepted as an alias of
  `pairing_code`: registrations land under the current code, gated calls pass, and on startup
  every row stored under a retired code (devices, VoIP tokens, rings, recaps, diagnostics) moves
  to the current one. Phones keep receiving pushes and rings while they update to a build with
  the new code. Clear the option once they all have.
- `pairing_code` no longer ships with a default. Set your own and never commit it.

## 1.27.4

**Live talk frees the door speaker 2.5 s after you let go, down from 10 s.** go2rtc keeps the
relay's RTSP pull open after the app's mic publish ends, so the input timeout decides when the
talk ends. The RTSP timeout is now 2.5 s. A live mic sends a packet every 20 ms, so a 2.5 s gap
means the button was released. Verified end to end: a published test phrase played at the door
(48 frames) and the call returned 200.

## 1.27.3

**Live talk: the RTSP mic pull opens.** The talkback helper gave every network input
`-rw_timeout`, which ffmpeg's RTSP demuxer does not have ("Option rw_timeout not found"), so the
mic stream never opened. RTSP inputs now get the demuxer's own `-timeout` (same 10 s);
http(s) play-url inputs keep `-rw_timeout`.

## 1.27.2

**Live talk: pull the mic stream over TCP.** go2rtc's RTSP server refuses UDP SETUP (`461
Unsupported transport`), and ffmpeg tries UDP first by default, so the pull failed and no audio
reached the doorbell. It now uses `-rtsp_transport tcp`. A talk that delivers zero frames now
returns a 502 ("no mic audio reached the doorbell") instead of `{"ok": true, "frames": 0}`.

## 1.27.1

**Live hold-to-talk at the doorbell: the relay now finds the app's mic stream.**

`/v1/doorbell/talk-live` checked that the app's mic publish had landed by asking
`frigate_base_url` + `/api/go2rtc/streams`. That is the public, login-gated hostname, so the
unauthenticated check always got a 401, the mic stream never "appeared", and every live talk
ended in a 409 that the app shows as "The door speaker is busy". It now asks go2rtc's own API
on `frigate_rtsp_host:1984` (the same LAN host the RTSP pull already uses). Needs app build 269,
which publishes the mic with go2rtc's `dst=` form. Before that build the publish itself was
refused with an HTTP 500, which is the error that showed on the phone.

## 1.27.0

**The doorbell rang, both phones were sent a ring, and neither one rang.**

Diagnosed against the real miss on 2026-09-08 at 19:45:56. The chain up to Apple was clean the
whole way — HA fired, the bridge forwarded, APNs returned 200 for both phones — and the only
record of it was a single aggregate line, `ring → 2 phones (failed 0)`, in a 100-line rolling
buffer. That line cannot answer *which* phone, *whose* token that is, or *what Apple said*, so
the actual cause (an answered CallKit call on the phone that never ended, silently suppressing
every later ring as a "duplicate") took an evening of forensics to corner. It is fixed in the
app; this release makes sure the next one takes a single read.

- **Every ring now writes one durable row per phone** — name, token tail, whether APNs accepted
  it, Apple's reason if not, and the `apns-id` Apple's own delivery logs are keyed on. Readable
  at `GET /v1/rings` (pairing-gated, like every other read of household detail) and printed
  per-phone to the log. Bounded at 500 rows — months of doorbell history, and it discards the
  oldest rather than growing.
- **VoIP tokens carry the phone's name.** They were bare 64-hex strings, so "sent to 2 phones"
  could not be checked against the two phones that exist. An older app build that sends no name
  can no longer blank a name already stored.
- **A ring is no longer stored and forwarded.** `send_voip` had no `apns-expiration`, so APNs
  would hold an undeliverable ring and retry it later — a phone ringing minutes after the visitor
  gave up, for a doorstep that is now empty. It is `0` now: deliver it at once or not at all. The
  bridge already retries a genuinely failed forward three times, so nothing is lost.

Together with the app's new `doorbell-call` diagnostics, the two ends now bracket the gap: this
side says what APNs accepted and for which phone, `/v1/diag` says whether that phone received the
push and rang.

_Tests: 286 checks across 10 suites (new `test_ring_log.py`, 19 checks — name preservation on a
nameless re-register, per-phone rows, cross-household isolation, rotation keeping the NEWEST
rings, clamped limits, and the expiration header)._

## 1.26.0

**Driveway deterrents from the app.** New `POST /v1/deterrent` (pairing-code gated) fires the Front
Driveway deterrent webhooks — cop lights, siren, voice warning, lights+siren, and full deterrent —
by forwarding to the matching Home Assistant webhook on the local core API (same Supervisor-proxy
mechanism as the doorpanel screens). The webhook IDs stay on the relay; the app only sends the
household pairing code + an action (+ optional seconds / voice-clip filename, both allowlisted/clamped).
Additive — no existing route changed.

## 1.25.0

**No more double notifications for one event.**

Frigate often splits a single continuous activity (a delivery, a lingering visitor) into two
overlapping review segments on the same camera, minutes apart, with identical objects — and the
relay pushed each, so you got two notifications for one delivery. `/v1/notify` now suppresses a
DIFFERENT review on the SAME camera whose object set is IDENTICAL to the one just alerted, within a
5-minute window (`dedup_window:<code>` config, default 300s; 0 disables). Strict by design —
identical object set only — because on a security system a missed real alert is worse than a stray
buzz: a new object class, a gap past the window, a same-review re-POST, or any parse error all still
deliver (fail-open).

## 1.24.0

**House Mode removed — alerts follow only the disarm/snooze gate now.**

The iOS app dropped House Mode (arm/away/night). The relay no longer suppresses camera pushes by a
stored Alarmo house mode in `/v1/notify` — with the app no longer setting a mode, that filter could
freeze and silently mute a camera forever. Delivery now rides ONLY the real-time household
disarm/global-snooze gate and each device's own notification prefs (fail-open throughout). The
`/v1/mode` read and `gate.MODE_MUTES` remain as inert, tested code; `/v1/set-mode` is unused by the
app but left in place (harmless) for now.

## 1.23.0

**The app can now tell you what went wrong on the phone.**

New `/v1/diag`: the iOS app ships its own error log here, so a problem seen while testing can be
read back afterwards instead of dying with the app. Until now the app only logged to stderr under
a debug build — which means the TestFlight builds actually in use recorded nothing at all.

- `POST /v1/diag` — pairing-gated and rate-limited like every other write. Caps 200 entries per
  request, 2000 characters per line, and prunes to the newest 20,000 rows, so a runaway error loop
  on a phone can't fill the server's disk.
- `GET /v1/diag?pairing_code=…&limit=…&since_ts=…&level=error` — read it back. Same pairing gate as
  the write: this is app-internal detail about a household's cameras and is not world-readable, and
  one household can never see another's lines.
- `DELETE /v1/diag` — clear the log for a household.

A malformed entry is skipped rather than raising: the one thing worse than a missing log is the
endpoint 500ing while the app is trying to report that something else broke. The app strips tokens,
pairing codes and passwords before anything is sent, and the relay clamps sizes independently
rather than trusting it to have done so.

_Tests: 267 checks across 9 suites (new `test_diag.py`, 21 checks — cross-household isolation,
bounds, rotation keeping the NEWEST lines, and malformed input not raising)._

## 1.22.0

**Notification text that finishes its sentence, and a rating you can trust.**

**The push body stopped mid-word on about a third of alerts.** Frigate hard-clamps its
`shortSummary` to 140 characters and cuts blind — measured over 61 rated reviews, 22 ended
mid-sentence ("…instead moving ", "…entering through the"). In every one of those, the `scene`
field held the same narrative, finished. The follow-up push now picks whichever field is actually a
complete sentence, and only falls back to a clamped one — trimmed, with an ellipsis — when there is
nothing whole to use.

**A hallucinated break-in alert can no longer wake the house.** One review was rated Level 2,
"Forced Entry Attempt", with an imagined crowbar — against two face-recognised residents carrying a
package, at the model's own confidence of **0.02**. That would have arrived as a red, audible,
Focus-breaking push. An escalation is now ignored when the model's confidence is under 0.35, or
when the subject is a recognised person (the rubric already said a verified person is Level 0
"regardless of time or activity"; the model overrode it, so it is enforced in code). The threshold
is measured: every legitimate Level 1 in the same sample sat at 0.5–1.0.

An untrusted rating reads as *unrated* — no traffic-light dot, no escalation — never as a green
all-clear, because "we don't believe this" and "this is normal" are different statements. Level 0
is exempt from the confidence floor, and neither guard can suppress a notification: they only
decide how loudly one lands.

_Tests: 246 checks across 8 suites (+17), pinning both directions of each guard — a confident
escalation on an unrecognised person still fires._

## 1.21.0

**Three ways a command or an alert could be lost silently — all of them reported success.**

**A doorbell ring that reached nobody now retries.** `/v1/doorbell-ring` returned 200 even when
every VoIP push failed transiently. The bridge reads a 2xx as "delivered", so it stopped retrying
*and* charged its 30-second ring-debounce window — a visitor pressing the button three times rang
nobody, leaving only "doorbell ring debounced" in the log. A ring is one-shot (the visitor is
already walking away), so a total transient failure is now a 502 the bridge retries. Deliberately
only when *nothing* got through: re-ringing a phone that already rang restarts its CallKit call,
which is worse than one phone missing it. Dead tokens that get pruned don't count, so a single
stale registration can't 502 the doorbell forever.

**Arm/disarm is no longer discarded when the broker socket has just dropped.** The request was
published at qos=0 and marked consumed regardless of the result. paho only queues QoS>=1 while
disconnected, and `is_connected()` still reports True for a socket that has died (broker restart,
HA restart) — so the publish was thrown away, never retried, and the app had already told the user
"ok" while the house stayed unarmed. Now qos=1, and a failed publish leaves the request for the
next tick. A 120-second age bound keeps that safe: an old command is dropped rather than fired
late, because an arm/disarm surfacing minutes after the tap is its own safety bug.

**AI descriptions no longer bypass your per-object and per-zone mutes.** The follow-up push carried
no labels or zones, so the relay fell back to label "object" and zones `[]` — which pass every
object and zone filter. Mute "person" on your phone and the instant alert was correctly suppressed,
then the description arrived seconds later as a *time-sensitive* banner titled "Person", breaking
through Focus for exactly the thing you muted. The follow-up now carries the same facts the alert
was judged on, so it inherits that alert's decision. Camera mutes and quiet hours were never
affected.

_Tests: 229 checks across 8 suites (new `test_delivery_integrity.py`, 33 checks, pins all three
plus the trap that sending labels would otherwise let the renderer overwrite the AI sentence with
"Person · 3:42 PM")._

## 1.20.1

**Traffic-light dot on the notification title.**

iOS gives no API to colour a notification banner, so the colour has to BE a character. The AI-rated
follow-up now leads with a dot matching the rating — green for routine, yellow for worth-a-glance,
red for worth-acting-on — readable on a lock screen without opening anything.

Green is shown deliberately rather than left blank: it says "the model looked at this and it's
normal", which is different information from an alert that was never rated at all. Those still
carry no dot, so an unrated alert never masquerades as a cleared one.

## 1.20.0

**Notifications now say what happened — and the AI decides whether to interrupt you.**

- The follow-up push already REPLACED the instant one in place (shared collapse id) to swap in the
  complete GIF, so whatever it carries is what you are left looking at. It now also carries
  Frigate's **review summary**: the notification becomes "Package Delivery at Residence — A person
  delivers multiple packages to the porch before departing" instead of "🧍 Person — Doorbell".
- **The threat rating drives the interruption level**, which is the actual point:
  * routine (0) — stays **passive**. A delivery upgrades quietly; it must not buzz you twice.
  * notable (1) — **time-sensitive**, breaks through Focus, still no sound.
  * concerning (2) — time-sensitive **and audible**, prefixed ⚠️.
  Both failure directions are bad: buzzing on every delivery trains you to ignore the app, and
  staying silent on something worth seeing defeats the point. So the rating OVERRIDES `silent`.
- `_review_ai_story()` waits up to 25s for the summary, because it is only generated once the
  review ends and the local model takes ~10-20s. It runs on the existing forwarding worker thread,
  never the MQTT loop, and returning None on timeout sends exactly the alert it would have sent
  before — a slow or disabled model degrades to the old behaviour rather than delaying alerts.
- `threat_level`, `ai_summary` and `ai_concerns` ride through to the app so the Review tab can show
  the same rating the push used. `ai_summary` is length-bounded so a runaway model can't bloat the
  payload.
- FAIL-QUIET throughout: a missing, negative, non-numeric or absent rating all read as routine. A
  language model produced that number and it decides whether a phone wakes someone up.
- `tests/test_smart_alerts.py` (22 checks) pins every interruption-level rule, the passthrough,
  the bound, and all the clamping. 191 relay checks across 7 suites.

## 1.19.1

**Fix: the first sync after a restart always fell back to switches.**

The alert-sync watcher started before MQTT finished connecting, so its very first tick could not
publish `frigate/profile/set`, correctly fell back to the switch path — and then marked the sync
done, meaning the profile path wasn't retried until the next mode change. Observed live: after the
1.19.0 update the log showed `frigate alert switches synced` and no profile publish. The watcher now
waits (bounded, 30s) for the MQTT connection before its first sync.

## 1.19.0

**House-mode changes are one MQTT publish instead of 18 Home Assistant switch calls.**

- Frigate 0.18 Profiles now drive per-camera alerting. A mode change publishes the mode name to
  `frigate/profile/set` and Frigate applies that profile's `review.alerts.enabled` overrides
  **atomically** — the switch path always had a window where half the cameras had flipped and half
  hadn't. Requires profiles in the Frigate config (one per mode); see the repo README.
- **The switch path is kept, not replaced.** It is still used whenever the household has CUSTOMISED
  a mode's camera matrix in the app, because the profiles baked into Frigate's config encode the
  DEFAULT matrix and cannot represent a list the user edits at runtime. Getting that wrong would be
  a security bug in the dangerous direction — muted cameras alerting, or expected cameras going
  quiet — so `_effective_mutes()` reports whether the live matrix still matches the defaults and
  only then is a profile used. The switch path is also the fallback if the publish fails.
- Published at **qos=1** (the broker retries the handoff) and **not retained** — a retained mode
  would be re-applied to Frigate on every reconnect, overriding a mode set since.
- New `use_frigate_profiles` option (default on) to force the switch path if ever needed.
- `tests/test_profiles.py` (26 checks) pins the default-vs-custom detection — including a custom
  map that merely reorders the default list, a one-mode edit not contaminating other modes, and
  malformed JSON failing safe — plus the publish contract and all three fallback paths.

## 1.18.0

**Bound the follow-up push's GIF so a long review can't produce a download the phone gives up on.**

- The GIF spanned the entire review. On a verified 95-second doorbell review that is **780 KB**,
  against ~200 KB for 20 seconds — and the notification service extension has a bounded window to
  fetch it, so on cellular the size decides whether an image appears at all. The window is now
  capped at ~20s.
- **Centered on the review's key moment, not its start.** Head-truncating that same review would
  have shown an empty porch: the delivery happened ~70s in. The window centers on the event's
  best frame (clamped into the review), slightly back-weighted so the approach is included.
  Unknown best frame falls back to the full review window rather than guessing.
- **Measured honestly: ~5% smaller across 12 real reviews**, because most are already under the
  cap. This is a worst-case guard for the long tail (a 52s review saved 29%), not a general win.
- The single event fetch now feeds both the GIF window and the pinned still, so this costs no
  extra requests. `tests/test_gif_window.py` (14 checks) pins the coverage invariant, the
  short-review no-op, the unknown-best fallback, and the end-rounding that a truncating `int()`
  got wrong.

### Note on image sizing
Adding `?height` to the *event* snapshots was investigated and deliberately **not** done: those
images come from the detect stream and are already 22–56 KB, so the parameter UPSCALES them —
the cropped thumbnail went 22 KB → 78 KB. `?height=720` is applied only where the source is
genuinely 4K (the recordings frame, 262 KB → 57 KB), which 1.16.1 already does.

## 1.17.0

**Live two-way talk was pulling the mic stream from the PUBLIC hostname, where the port isn't open.**

- `/v1/doorbell/talk-live` derived the RTSP host from `frigate_base_url` — the public name the
  phones use. go2rtc's RTSP port (8554) is only exposed on the LAN; the tunnel forwards 443, and
  8555 is forwarded for WebRTC. Measured: `192.168.1.204:8554` connects instantly, while
  `frigate.plexserver525.com:8554` times out. So the relay tried to pull the just-published mic
  stream from an address nothing answers, hung until ffmpeg gave up, and the failure escaped as an
  opaque **500**. The soundboard and TTS kept working because they play a local FILE and never
  touch RTSP — which is exactly why only *live* talk appeared broken.
  New **`frigate_rtsp_host`** option (set it to the Frigate host's LAN IP). Empty keeps the old
  derivation, so existing installs are unchanged.
- **talk-live no longer 500s silently.** It only caught `TalkbackError`, so a socket timeout, an
  ffmpeg spawn failure or a parse error escaped as a bare 500 with no body and nothing in the log.
  Now returns a 502 carrying the real reason and prints it.
- **A doorbell ring is retried (3 bounded attempts).** `_post_doorbell` posted once; a single
  failure — relay mid-restart, a momentary blip — lost the ring permanently, and a ring is a
  ONE-SHOT event: the visitor presses once and walks away. That is "the doorbell rang and my phone
  never rang", with nothing left in the log to explain it. 4xx is not retried (it won't fix
  itself), and an exhausted retry now logs `doorbell ring LOST` explicitly.

## 1.16.1

**The follow-up notification now shows THIS review's footage, not the whole event's.**

- The GIF on the final push came from `/api/events/{id}/preview.gif`, which spans the tracked
  object's ENTIRE lifetime — 82 seconds on a verified doorbell review, most of it unrelated to
  what the alert was about. It now comes from
  `/api/{camera}/start/{review_start}/end/{review_end}/preview.gif`, scoped to exactly the
  review's own window. Verified resolving on 20/20 recent alerts.
- Guarded the still image against a long-lived track. `/api/events/{id}/snapshot.jpg` returns the
  event's highest-scoring frame and Frigate keeps re-choosing it while the event lives, so the URL
  re-resolves on every fetch — and the final push (which REPLACES the first via the shared
  collapse id) could end up showing a moment far from the alert. A parked car Frigate keeps alive
  can point hours away. `_pinned_frame_time` clamps the frame into the review window and renders
  it from recordings at that fixed instant.
- Deliberately conservative: the clamp is used ONLY when it actually moves the time, and only
  after probing that recordings can render it (a 404 would mean no image at all — worse than a
  drifted one). Measured across 20 real alerts it engaged 0 times, falling back to the proven
  event snapshot every time. That is the intent: Frigate's best-frame choice is usually right
  (a verified 70s-late frame showed the delivery, while the "canonical" earlier frame showed an
  empty porch), so this does not second-guess it — it only rescues the outlier.

## 1.16.0

**One phone's iOS Focus no longer silences the whole household.**

- **A Focus (Do Not Disturb, Sleep, Driving…) was making a house-wide security decision.**
  The app's Focus filter wrote the HOUSEHOLD gate (`/v1/gate`), so when one person's Do Not
  Disturb turned on, camera alerts stopped for *every* phone on the pairing code — for eight
  hours, with nothing on screen explaining why. A Focus belongs to one person's device.
  `/v1/device-prefs` now takes a `focus_snoozed_until` field stored per device token, and
  `gate.would_deliver` honors it as a per-device hard mute ("focus snooze"). The household gate
  is untouched by a Focus.
- The Focus mute is stored under its own `focus:{token}` key, NOT inside the soft-prefs blob.
  Two different processes write these (the app posts the full prefs blob; the Focus filter runs
  in the widget extension and knows only the deadline), and `/v1/device-prefs` replaces what it
  stores — one shared key would have let a Focus write wipe the phone's camera mutes and
  triggers. Both fields are now optional and absent means "don't touch", so neither writer can
  clobber the other. The horizon is clamped to 24h like the household snooze, so a Focus whose
  "ended" callback never arrives can't mute a phone indefinitely.
- **The household gate now records WHO silenced it and WHEN** (`by` / `at`, surfaced as
  `gate_by` / `gate_at` on `GET /v1/mode`). A household snooze can come from any phone, a
  widget, Siri, the watch or CarPlay, and until now nothing recorded which — "why did my
  notifications stop?" could only be answered by reading the relay by hand. Attribution is
  stamped only while the gate is actually suppressing, and cleared on resume.
- **New `POST /v1/focus-mute`** — the endpoint the app's Focus filter (running in the widget
  extension, where it knows only the deadline) actually posts to. Kept separate from
  `/v1/device-prefs` so a partial body can never reach an OLDER relay, where `prefs` defaulted
  to `{}` and would have been stored as "wipe this phone's soft prefs". Against ≤ 1.15.0 the
  path simply 404s and does nothing, so the app is safe to install before or after this update.
  `/v1/device-prefs` still accepts `focus_snoozed_until` for the main app's full sync, which
  is how a mute the extension failed to clear gets healed.
- New `tests/test_focus_snooze.py` (33 checks) pins the per-device separation, the
  no-clobber invariant in both directions, the clamp, the dedicated endpoint, and the
  attribution lifecycle.

## 1.15.0

**Hardening pass — admin auth bypass, a disk-fill DoS, and three delivery races.**

- **Admin login lockout was bypassable.** `admin.py`'s brute-force lockout trusted a
  client-supplied IP header unconditionally — a caller could forge a fresh fake IP on every
  attempt so the fail2ban-style lockout never triggered against any one key, enabling unlimited
  password guessing. A successful login exposes the plaintext household pairing code. Fixed by
  sharing the same trusted-proxy check `main.py`'s rate limiter already had (new `net_trust.py`).
- **Four endpoints let anyone write to the database with no pairing-code check**:
  `/v1/style`, `/v1/ai-cameras`, `/v1/recap`, `/v1/device-prefs`. Combined with `/v1/style`'s
  unbounded body, this was a disk-fill DoS (~1.9GB/min possible from one IP); `/v1/device-prefs`
  let a leaked device token alone silence that phone's real alerts. All four now require the
  household pairing code, matching every sibling mutating endpoint.
- **Rate-limiter crash under load**: the `_hits` eviction sweep could raise "dictionary changed
  size during iteration" under internet-scan-style traffic (an unhandled 500).
- **Duplicate alert / lost GIF-upgrade race**: a rapid run of Frigate review updates could
  dispatch the same alert twice, or silently lose the follow-up complete-GIF push forever if the
  review ended before the first alert confirmed delivery.
- **Daily recap could silently skip a day** on a same-day timezone change (travel) that crossed
  midnight before the scheduled hour — now catches up with a best-effort recap for the missed day.
- **Dead-token pruning could race a device re-registering** at the same moment, deleting its
  fresh registration instead of the actually-dead one.

## 1.14.1

- **Foreground mute re-check can now see the real object/zone.** `build_payload` forwards
  `label`/`zones`/`score` in the APNs `userInfo` (mirroring the same fields the per-device gate
  already evaluated server-side). The app's foreground `willPresent` re-check previously hardcoded
  a placeholder label since the push carried nothing to check against — a phone that muted a
  specific object type or zone (not the whole camera) still saw a foreground banner for it.

## 1.14.0

**Second hardening pass (audit findings).**

- **A transient APNs blip no longer silently drops a household's alert.** `/v1/notify` always returned
  HTTP 200 even when every phone's push failed for a transient reason (APNs timeout / 5xx / 429), so
  the bridge stamped the review "sent" and — the review having ended — never retried. It now returns
  503 when every reachable device failed transiently (not a dead-token prune, not a per-device mute),
  so the bridge's existing retry fires. This was the worst failure mode for a security app.
- **Daily-recap DoS closed.** `/v1/recap` clamps `tz_offset` to ±24h and `hour`/`minute` to valid
  ranges — an out-of-range value made `datetime.timezone` raise every scheduler tick and killed the
  household's recap until manually overwritten.
- **SQLite WAL + busy timeout**, so a burst of alerts × several phones while the bridge writes recap
  events can't surface as "database is locked" 500s.
- **play-url SSRF hardening**: the ffmpeg network input now carries a protocol whitelist so a
  malicious redirect can't pivot to `file://` (local-file exfil) or exotic schemes.
- **TURN error no longer leaks the Cloudflare Key ID** to the (paired) caller — logged server-side only.

Known/accepted (not changed): `/v1/gate` can suppress camera-detection pushes with just the pairing
code — that's the intended "pause my notifications" household toggle (a real break-in still alarms via
the separate HA critical channel), so it is deliberately NOT gated behind the Alarmo code.

## 1.13.1

- **Test push no longer dead-ends or bumps the badge.** The in-app "Test" button's push carried a
  synthetic `review_id` and an `apex://review?id=relay-test` link — so tapping it opened a review
  detail that 404s, and the app-icon badge ticked up for a diagnostic. It now drops the review id
  (no badge bump) and opens the camera wall (`apex://cameras`) on tap.

## 1.13.0

**Security + delivery-reliability audit fixes.**

- **Auth gates (were missing):** `/v1/mode` (house mode — drives the camera mute filter),
  `/v1/set-mode` arming, and `/v1/doorbell-ring` now all require the household pairing code —
  previously an unauthenticated request could silence every camera alert, arm the alarm, or ring
  all phones. Legitimate callers (the bridge, the app) already send the code, so nothing breaks.
  The `/v1/doorbell-ring` fallback to the configured code was removed.
- **Rate limiter now keys on the real client IP** (`cf-connecting-ip`/`x-forwarded-for`) instead of
  the shared tunnel address, and never throttles the in-house bridge — so an attacker can no longer
  exhaust one global bucket and cause the relay to 429 real alerts.
- **Alert delivery is now confirmed before dedup:** the bridge stamps a review stage as "sent" only
  after the relay returns 2xx, and retries 429s — previously a relay restart or a rate-limit could
  permanently drop an alert (its later updates saw it as already sent). This is the worst failure
  mode for a security app; it's closed.
- **SSRF guard on `/v1/doorbell/play-url`:** external (tunnelled) callers can no longer point the
  relay's ffmpeg at private/loopback hosts. The in-house bridge is exempt so LAN-hosted Home
  Assistant TTS still plays at the door.
- **Snooze is bounded** (≤24 h) so a leaked pairing code can't silence notifications indefinitely.
- **Badge accuracy:** replace/announce/final pushes are flagged `no_badge` so the app-icon badge
  stops over-counting AI-description follow-ups.
- **Daily recap** is only marked sent when a phone actually received it (retries instead of skipping
  the day on a transient APNs blip).

## 1.12.0

**LIVE hold-to-talk to the doorbell speaker — real two-way conversation.**

- **New `POST /v1/doorbell/talk-live`**: pipes the app's live microphone straight to the Aqara
  doorbell speaker. The app publishes its mic into go2rtc's `apex_talkback` stream over WebRTC,
  then calls this; the relay pulls that stream (RTSP from the Frigate host, derived from
  `frigate_base_url`) and streams it to the doorbell over the existing native Aqara LAN talkback
  protocol. Releasing the talk button ends the publish → the stream EOFs → the session closes
  cleanly through the normal tail/drain path.
- Guards: household pairing code required (same as all talkback), waits up to ~3s for the mic
  publish to actually land in go2rtc before opening the door speaker (no phantom speaker pops),
  single-session lock shared with clip playback (busy → 409), 120s hard backstop per hold.
- No `-re` pacing on the live input (it's already real-time), unlike clip playback.
- Server prerequisite: an `apex_talkback:` stream entry (no sources) in Frigate's go2rtc config —
  the app's WebRTC publish is the producer (already applied to the household Frigate).

## 1.11.0

**Remote full-res WebRTC via Cloudflare TURN — live view works away from home on Frigate 0.18.**

- Frigate 0.18 removed the go2rtc HLS live route, so live view is now WebRTC-only. WebRTC media
  can't cross the household's Cloudflare HTTP tunnel — on the LAN it reaches go2rtc's host
  candidate directly, but away from home that candidate is unreachable, so every remote live tile
  went black. The app was already built to fetch TURN relay credentials from the relay; that
  endpoint just didn't exist yet.
- **New `POST /v1/turn-credentials`** mints short-lived **Cloudflare Realtime TURN** ICE servers
  (gated by the household pairing code) so the phone can relay full-res, sub-second WebRTC through
  Cloudflare's edge when direct fails. The relayed media is end-to-end DTLS-encrypted — Cloudflare
  forwards packets but cannot see the camera. Creds are cached and shared household-wide, re-minted
  only near expiry, so a wall of phones opening streams doesn't hammer the Cloudflare API.
- **Setup:** create a TURN key in Cloudflare → Realtime → TURN, then set `turn_key_id` and
  `turn_api_token` in the add-on Configuration. Free tier is 1,000 GB/month (TURN is only used
  away from home; on the LAN the connection is direct and free).


## 1.10.8

**Widgets follow the house mode with the app closed.**

- When the house mode actually changes, the relay now fans a **silent background push** to every
  phone — the app wakes for a second, refreshes the shared mode, and repaints the Lock Screen
  widget + Control Center. Before this, those surfaces only updated when the app was opened
  (they're fed by the app's foreground poll), so arming from HA/the keypad left them stale.
- No banner, no sound — it's a content-available push (APNs `background`/priority-5), a few per
  day at most.


## 1.10.7

Hardening pass from a full audit of 1.10.5/1.10.6 (all confirmed-by-review fixes):

- **Fix: a failed ring forward no longer eats the visitor's retry press.** The debounce window is
  now only charged on a CONFIRMED 2xx from the relay — previously a relay blip meant the first
  press rang nobody AND the retry press was debounced, so the doorbell was silent for the whole
  window.
- **Fix: a failed Frigate switch sync now retries within seconds instead of being recorded as
  done.** HA errors (restart, 401/500) were swallowed and the sync marked complete — Frigate's
  per-camera alert switches could sit wrong (including cameras left MUTED in Away) for up to 10
  minutes. The watcher now verifies both service calls succeeded and retries every 3s until they do.
- **Fix: the mode editor's camera roster fallback now includes the never-muted cameras**
  (Front Driveway, doorbell) — a union of mute lists alone omitted exactly the always-alerting ones.


## 1.10.6

**Doorbell ring debounce — button mashing rings once, not over and over.**

- A visitor re-pressing the doorbell while your phones are already ringing used to restart the
  CallKit call each press. Re-presses are now dropped at the bridge (no VoIP push is even sent)
  for `doorbell_ring_debounce` seconds after the last forwarded ring — the industry-standard
  behavior (Ring/Nest ring once per visit). New option, default **30s**, 0 disables.

## 1.10.5

**Editable per-mode camera alerts (household-wide) + snooze visibility.**

- **New: the house-mode camera alert matrix is now editable from the app** (Settings →
  Notifications → House Mode Alerts) instead of hardcoded. `POST /v1/mode-map` stores the
  household's per-mode mute lists (one map per pairing code — every phone follows it);
  `GET /v1/mode` now returns the full effective matrix (`map`, `map_custom`, `cameras`) so the app
  can show exactly what alerts in each mode. Fail-open preserved: mute-lists, so a new camera
  always alerts until explicitly turned off. Reset-to-defaults supported.
- **New: the bridge mirrors the matrix into Frigate itself.** On every house-mode or map change
  (and a 10-min self-heal), the bridge flips each camera's `review_alerts`/`review_detections`
  switches via the HA API so Frigate stops creating alerts for muted cameras — the app, relay,
  HA and the Frigate PWA all agree. This replaces the hardcoded lists in the
  "Frigate Alerts Follow House Mode" HA automation (which can be disabled once this runs).
- **Fix: household snooze/disarm is now VISIBLE.** `GET /v1/mode?pairing_code=…` reports
  `snoozed_until`/`disarmed`, and the app shows a loud banner ("All notifications snoozed …"),
  with one tap to resume — a snooze set from Siri/a widget/a partner's phone used to silently
  eat every alert with no indication anywhere ("why am I not getting notifications").
- **Fix: dead tokens registered under the wrong APNs environment are pruned** (the
  `403 BadEnvironmentKeyInToken` device that failed on every single push).

## 1.10.4

Add: playing a saved doorbell clip now also flips the matching **Doorpanel** screen (screen + voice
from one tap in the app's soundboard). Maps clip slug → panel button via the Supervisor HA API
(no-op if unmapped or the panel isn't installed). Slugs → screens:
no-soliciting deterrents (recorded-warning/not-interested/you-were-warned/nice-try) → GO AWAY;
be-right-there / leave-it-at-the-door-please / thanks-delivery → their friendly screens.


## 1.10.3

Fix: doorbell talkback cutting off words "all over the place" (sometimes the first word, sometimes
the last, inconsistently). This is the real cause behind what 1.10.2's silence padding only partly
masked.

- Root cause: the RTP audio was sent as a **burst**, not a real-time stream. `ffmpeg -re` was
  supposed to pace the clip to real time but doesn't here — it dumps the entire clip into the pipe
  in ~30ms — so all ~26 audio packets hit the camera at once. The doorbell's jitter buffer is sized
  for a live ~16 kHz stream (one 64ms frame every 64ms); a flood overruns it and it drops whatever
  won't fit, which is why the lost words were random rather than always the first.
- Fix: the relay now **meters the whole RTP stream itself** on a monotonic schedule — packet N
  leaves at start + N×64ms — instead of trusting ffmpeg's pacing. Silence lead-in, the clip, and
  the silence tail are one continuous, evenly-paced stream, exactly what the camera expects.
- Also sets the RTP **marker bit** on the first packet (start-of-talkspurt), so the camera opens
  its speaker / resets playout cleanly at the top of each clip.

## 1.10.2

Fix: doorbell talkback / "Say" no longer cuts off the first and last words.

- The Aqara opens its speaker ~0.5–0.8s **after** the START_VOICE handshake and primes on the RTP
  audio stream itself, so streaming the clip immediately swallowed the first word; and firing
  STOP_VOICE the instant ffmpeg reached EOF flushed the decode buffer before it had played the
  last word. Short phrases (a TTS "hello" or a one-word name) lost roughly half of what was said.
- The full audio was always transmitted — verified the ffmpeg encode is faithful (a 2.0s source
  yields 2.1s / 33 frames) — so this was purely a camera playback-window problem, not truncation.
- Fix: bracket the real audio with **paced AAC silence** — a ~0.8s lead-in warms the speaker while
  wall-clock elapses, a ~0.5s tail keeps the RTP stream alive so the buffer drains, then a short
  pause before STOP_VOICE. RTP sequence + timestamps stay continuous across the padding, so the
  camera sequences playback correctly. (An ffmpeg `-af adelay` lead-in was tried first and rejected:
  under `-re` it emits non-monotonic DTS and the silence is dropped entirely.)
- Silence frames are generated once via ffmpeg and cached; if ffmpeg can't run the padding is
  simply skipped (same behavior as before), never a failure.
- The three windows are **tunable from the add-on Configuration tab** — `doorbell_lead_ms` (800),
  `doorbell_tail_ms` (500), `doorbell_drain_ms` (300) — since the exact warm-up is firmware-
  dependent. If a word is still clipped, raise the matching value and restart; no rebuild needed.

## 1.10.1

Hardening pass on 1.10.0's talkback (full audit):

- **Fix: the HA "Reachable" sensor no longer opens a voice session on the camera.** The bridge
  polls reachability every ~30s; the probe used the real START_VOICE handshake, which could
  collide with (or cut off) a clip actually playing. It's now a plain TCP connect — non-invasive.
- **Fix: playing a clip can no longer delay the doorbell RING.** Talkback commands from HA ran on
  the MQTT loop thread, so a 30s clip blocked ALL message handling — including the ring →
  CallKit push — until it finished. They now run on worker threads. (Same for the entity publish
  on reconnect.)
- **Fix: a hanging play-url source can no longer wedge talkback until restart.** ffmpeg gets a
  10s network I/O timeout + a hard output-duration cap, plus a kill-timer backstop, so the play
  loop always terminates and the camera's one voice session is always released.
- **One clip at a time, cleanly.** Concurrent plays (app clip + HA say at once) used to collide on
  the camera; the second play now fails fast with 409 "talkback busy".
- Camera-busy/no-answer handshake failures now return a proper 502 instead of a raw 500; upload
  size is enforced without buffering an oversized body; preset saves are atomic + lock-protected
  (a crash can no longer orphan every saved preset); re-saving a preset in a different format no
  longer strands the old file; talkback endpoints refuse to run if the relay has no pairing code.

## 1.10.0

- **Talk to the doorbell — play audio to the Aqara G400 speaker.** The relay can now speak the
  Aqara camera's LAN talkback protocol directly (TCP :54324 control + UDP :54323 AAC-LC RTP, no
  cloud/hub/auth), so the app can send audio to the doorbell. Foundation for two-way talk + a
  soundboard of pre-recorded/recorded clips.
  - New endpoints: `POST /v1/doorbell/clip` (upload an audio clip → plays now, optionally saves it
    as a preset), `GET /v1/doorbell/clips` (list saved presets), `POST /v1/doorbell/play` (play a
    saved preset), `POST /v1/doorbell/delete`, and `GET /v1/doorbell/status`
    (configured + reachable). All require the household pairing code; talkback actuates the door
    speaker so the code is enforced.
  - Any format the app sends is transcoded with ffmpeg to the camera's required AAC-LC ADTS,
    16 kHz mono. Saved presets live in the add-on's `/data` volume.
  - **New options:** `doorbell_ip` (the camera's LAN IP — set this to enable talkback) and
    `doorbell_gain` (playback loudness multiplier, default `3.0`). ffmpeg is now bundled.
  - Protocol validated live against a real G400.
- **Exposed to Home Assistant.** The bridge publishes an "ApexSight Doorbell" device via MQTT
  discovery so you can talk to the door from HA too: a **Reachable** connectivity sensor, a **Last
  Talkback** sensor, a **Say** text box (type text → the door speaks it), and a **press-button per
  saved clip** (press → it speaks at the door). Three command topics let automations speak:
  `apexsight/doorbell/say` (plain text → local TTS → door), `apexsight/doorbell/play_url` (any
  audio/TTS media URL), and `apexsight/doorbell/play_clip` (a preset slug). Entities self-heal
  (retained, republished each cycle).
- **Local text-to-speech.** With `homeassistant_api: true`, the add-on renders `say` text through
  Home Assistant's TTS (`tts_get_url`) and plays it at the door — pair it with the **Piper** add-on
  for a fully-local neural voice (no cloud). Engine is configurable via `doorbell_tts_engine`
  (default `tts.piper`; also accepts a legacy platform like `google_translate`).

## 1.9.0

- **Doorbell ring → a real CallKit call.** When the doorbell button is pressed, the relay now sends
  a PushKit **VoIP** push so the phones ring with the native full-screen incoming-call screen (works
  on the Lock Screen), and answering opens ApexSight's live doorbell view + two-way talk.
  - New `POST /v1/register-voip` (the app registers its VoIP token) and `POST /v1/doorbell-ring`
    (fans a VoIP push to every phone in the household). The bridge forwards MQTT `apexsight/doorbell`
    (published by an HA automation on the ring sensor) to it.
  - VoIP pushes reuse the same `.p8` key but the `<bundle>.voip` topic + `voip` push type; dead
    VoIP tokens are pruned like APNs tokens.

## 1.8.2

- **Fix: House Mode / Armed By sensors could fail to appear.** They published their MQTT discovery
  config only once — the same connect-race that hid the phone entities in 1.7.0. They now
  re-publish every cycle (retained, idempotent) so they self-heal, exactly like the phone entities.
  Entity names trimmed to "Mode" / "Armed By" (the device already reads "ApexSight House").

## 1.8.1

- **Snappier arm/disarm.** The bridge now checks for a pending app arm/disarm request every 1s
  (was 2s), so the round trip the app waits on is a second shorter.

## 1.8.0

- **House Mode + Who-Armed sensors, and arm/disarm from the app.** The relay/bridge now expose the
  home's arm stage to HA and accept arm/disarm requests from the iOS app.
  - **`sensor.apexsight_house_mode`** — Home / Night / Away (the actual arm stage), with the muted
    cameras for that mode as an attribute. **`sensor.apexsight_armed_by`** — who last set it, and
    when. Both under a new "ApexSight House" device.
  - **Richer phone entities.** Each phone now also gets an **online** connectivity binary sensor,
    and its sensor carries live notification posture — `notifications` (Active / Snoozed /
    Disarmed), `muted_cameras` count, and `quiet_hours` — real state to automate on.
  - **Arm/disarm from the app.** New `POST /v1/set-mode`; the bridge forwards each request to HA
    over `apexsight/mode/set` for an automation to arm Alarmo. Requests are **consume-once** (a
    monotonic seq, remembered across restarts) so a bridge restart can never re-fire a stale
    disarm. **Security:** disarming (Home) requires the Alarmo code in the request — validated by
    Alarmo itself — so the public pairing code alone can never drop the alarm; arming rides the
    pairing code. The disarm code is scrubbed from storage right after it's forwarded.

## 1.7.1

- **Fix: per-phone entities never appeared.** The bridge published each phone's MQTT discovery
  config exactly once — but that first publish could fire in the split second before the MQTT
  socket finished connecting, so it was dropped and the entity never showed up. The bridge now
  publishes only while actually connected, re-publishes the retained discovery every cycle (and
  once immediately on each connect), so the entities appear promptly and self-heal across any
  reconnect or broker restart. Logs `published N phone entities to HA`.

## 1.7.0

- **Every phone shows up in Home Assistant, by name.** Each iPhone paired to the relay is now
  published to HA as its own entity via MQTT discovery — grouped under one "ApexSight Phones"
  device, named whatever you set the phone to in the app ("Brandon's iPhone", "Taylor's iPhone").
  The entity is a last-seen timestamp sensor with the phone's pairing, environment and online
  status as attributes. This is the foundation for the "who armed" + arm-from-app automations.
  - The relay stores each device's name (new `device_name` column; migrated in place); the app
    sends it on register and keeps it fresh on the foreground sync. A name-only refresh never
    touches the device's APNs environment.
  - The bridge (the process with the MQTT connection) reconciles the entities against the device
    list every ~30s, retained, and clears the entity for any phone that unregisters.

## 1.6.0

- **House mode → camera alerts.** The relay now applies the home's Alarmo mode (Home / Night /
  Away) as a house-level camera filter on app-closed pushes. Home alerts only Front Driveway +
  Doorbell; Night adds Side Gate, Backyard and Garage; Away alerts every camera. Frigate keeps
  recording + detecting everything in all modes — only alerting changes.
  - HA publishes the mode to MQTT `apexsight/mode` (retained) on each Alarmo state change; the
    bridge forwards it to the new `POST /v1/mode`; `/v1/notify` suppresses cameras that mode mutes.
  - Modes are stored as MUTE-lists (a camera you add later defaults to alerting), and the whole
    layer is FAIL-OPEN: an unknown/blank mode, or an unrecognized value, delivers everything. Away
    mutes nothing — the safe default. This gates only camera-detection pushes; the alarm-triggered
    critical alert is a separate HA channel and always fires.

## 1.5.0

- **Full per-device notification gate, app-closed.** The relay now evaluates every device's own
  notification preferences before delivering — per-camera, per-object, and per-zone mutes, quiet
  hours, per-camera snoozes, and custom triggers (which can re-open a muted combo, exactly like the
  app). Each device syncs its prefs via `POST /v1/device-prefs` (keyed by device token); the gate
  mirrors the app's `wouldDeliver` decision. Previously only Disarm, global Snooze, and a whole-camera
  mute were honored app-closed.
- **Fail-open by design.** Any uncertainty — no prefs synced yet, malformed data, unknown camera,
  timezone in doubt — delivers. A missed alert is never acceptable in a security/baby-monitor system;
  the only way to suppress is an affirmative, confident mute. Disarm and global Snooze-all stay
  real-time household state (they're settable from Siri/widgets), so a stale per-device blob can
  never suppress a live alert after a re-arm.
- Every delivery decision is logged per device (`[gate] <token>… deliver/SUPPRESS: <reason>`) so
  behavior is auditable in the add-on logs.

## 1.4.2

- **Correct snapshot/GIF on notifications.** The bridge picked `detections[0]` (raw MQTT
  order) for the notification image, which on a multi-detection review is frequently the
  wrong moment — Frigate re-links long-lived parked-car tracks into fresh reviews. It now
  selects the detection at the review's canonical thumbnail moment (`thumb_time`), matching
  the iOS app's own selection. Verified against live reviews (e.g. a 16-detection review went
  from 32s off to 1s off).
- **Per-camera notification mute now works with the app closed.** New `POST /v1/muted-cameras`
  lets the app sync which cameras have notifications turned OFF; the relay suppresses pushes for
  those cameras at delivery time. Previously the per-camera toggle only gated foreground
  delivery, so a disabled camera still buzzed when the app was closed.
- **Fixed a dropped-alert on escalation.** A review first seen as a plain `detection` had its
  alert stage marked "already sent" while `alerts_only` posted nothing — so when it later
  escalated to `alert`, the real alert was deduped and never delivered. The alert stage is now
  gated on `alert` severity (under `alerts_only`), matching the delivery filter.

## 1.3.0

- **Daily Recap with the app closed.** The relay now sends the once-a-day summary
  itself at your chosen local time, so it arrives even when the app has been closed
  for hours (background refresh can't be relied on for a fixed time). The app syncs
  the schedule via `POST /v1/recap`.
- **Built entirely from MQTT — no Frigate HTTP query, no extra config or auth.** The
  bridge now also subscribes to `frigate/events` and accumulates the day's activity
  into the shared DB; the relay summarizes it (events, who was seen, busiest camera,
  deliveries) and pushes the recap.
- The in-app local recap now stands down whenever instant push is configured, so the
  daily summary is never delivered twice.

## 1.2.0

- **Disarm / Snooze now silence app-closed pushes.** The relay honors a per-household
  gate the iOS app syncs via the new `POST /v1/gate` endpoint: when you Disarm or
  Snooze (from the app, a widget, Siri or CarPlay) the relay suppresses delivery
  instead of pushing anyway — matching the in-app behavior. (Changes made while the
  app is fully closed take effect on the next time you open it.)

## 1.1.0

- **App-controlled notification style.** The relay now renders title / body / media
  from raw event fields using a per-household style the iOS app saves via the new
  `POST /v1/style` endpoint — so the in-app Alert Style screen shapes even
  app-closed instant pushes. Defaults mirror the SgtBatten blueprint (full emoji
  map, `entities · zone · confidence% · time`, sub-label-first).
- **Cropped snapshot → full GIF.** Instant alert carries a tight cropped bbox
  snapshot; the review-end "final update" swaps in the complete animated GIF via
  the shared APNs collapse id (no duplicate notification).
- **Lock-screen actions** (View Live / Review / Silence) supported via the payload.
- **Reliability:** the bridge retries relay POSTs with backoff so a transient blip
  no longer drops an alert; quieter "final update" pushes (passive, no second buzz).

## 1.0.0

- Initial release. All-in-one add-on: APNs relay (FastAPI + web GUI) **and** the
  Frigate MQTT bridge in one container, for Home Assistant OS.
- OPEN WEB UI button → admin page (upload `.p8`, set Key/Team/Bundle IDs, devices,
  test push). Username + password login with brute-force lockout.
- Bridge auto-discovers the HA MQTT broker and forwards `frigate/reviews` alerts
  to the local relay; pairing code pre-filled with the shared default.
- Publishes port 3421 for the public API; APNs key + registrations stored in the
  add-on's persistent `/data` volume.
