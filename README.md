# awgather

**Aither World Gather.** Community events that live in your calendar and your Discord
at once: RSVP once, get reminded, and see who actually came.

A community event usually lives in three places that never agree: the Discord event,
somebody's calendar, and a pinned message. awgather keeps one record and pushes it
everywhere:

| surface | what awgather does there |
|---|---|
| Discord scheduled event | creates the voice-channel event, starts it at the start time, completes it at the end; a member's **Interested** counts as an RSVP |
| your calendar | the **source of truth** for title and time: move it there and Discord follows; delete it there and the event is cancelled everywhere; tag a calendar event `#gather` and it becomes a community event |
| members' DMs | a reminder 24 hours and 15 minutes before, each with a **Stop reminders** button |
| the voice channel | samples who is in the channel while the event runs |
| the announce channel | one recap afterwards: who signed up, who came, what is next |

## Try it

```bash
pip install -e .
awgather --self-test                       # the engine against fakes, no network
export DISCORD_BOT_TOKEN=...                # a BOT token with Manage Events
awgather create --guild G --channel VOICE --title "Community Hangout" \
  --start 2026-11-21T20:00:00Z --end 2026-11-21T22:00:00Z --tz America/Los_Angeles
awgather list
awgather sync --guild G                    # reconcile Discord <-> calendar
awgather tick                              # reminders, start, attendance, recap
```

Run `awgather tick` every minute (or load the Discord plugin, which runs the clock
for you) and `awgather sync` every few minutes.

## Configuration

| variable | meaning |
|---|---|
| `DISCORD_BOT_TOKEN` | the bot token (never a user token; refused) |
| `AWGATHER_CALENDAR_ID`, `AWGATHER_CALENDAR_USER` | the calendar that is the source of truth, and its owner |
| `AWGATHER_GENESIS_URL` | the calendar API base |
| `AWGATHER_IDENTITY_URL` | where a Discord id is resolved to a linked account |
| `AWGATHER_FLUX_URL` | where live `awgather.*` events are emitted (optional) |
| `AWGATHER_DEFAULT_CHANNEL`, `AWGATHER_CALENDAR_GUILD` | where `#gather` calendar events are held |
| `AWGATHER_HOME` | where `events.json` lives |

A surface that is not configured is reported in the event's `sync_errors` and retried
by the next `sync`; it is never reported as done.

## Discord commands

Loaded as the `gather` plugin: `/event create` and `/event cancel` (Manage Server),
`/event list`, `/event rsvp`, `/event reminders on|off` (everyone), plus Going / Maybe /
Can't make it buttons on every listing.

MIT licensed.
