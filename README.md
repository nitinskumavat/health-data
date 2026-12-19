# Palmetto member records service

This service takes the member export from Atlasyn, cleans it up, and combines any duplicate
rows into one trusted record per member. Care managers and the outreach agent use it to look up
members and to get a list of who to call about their blood pressure (CBP) and diabetic eye exam
(EED) gaps.

It's live at https://health-data-39nt.onrender.com. The interactive API docs are at
[/docs](https://health-data-39nt.onrender.com/docs). It's on a free plan, so if nobody has used
it for a while, the first request takes up to a minute while it wakes up. The API key for the
live service is included with my submission.

## Running it locally

You need Docker. From the project folder:

```bash
docker compose up --build
```

That starts a Postgres database and the service on http://localhost:8000. When the service
starts, it sets up the database tables and loads the files in `data/`. Running it again is
safe: rows it has already seen are skipped, so nothing is counted twice.

A few requests to try:

```bash
K='X-API-Key: dev-palmetto-key'

curl localhost:8000/health
curl -H "$K" localhost:8000/members/SYN-M-914071
curl -H "$K" "localhost:8000/worklist?care_manager=Dube%20N."
curl -H "$K" localhost:8000/admin/status
```

To run the tests (no Docker needed):

```bash
uv sync
uv run pytest
```

### What you can call

| Request | What you get |
|---|---|
| `GET /members/{member_key}` | One member's record |
| `GET /members?care_manager=...&gap=CBP` | Members for a care manager, optionally with an open gap |
| `GET /worklist?care_manager=...` | Who to call, in order, and who was left out and why |
| `POST /members/{member_key}/outcomes` | Save the result of a call, e.g. `{"outcome": "voicemail"}` |
| `GET /admin/status` | Load history, record counts and rejected rows |
| `GET /admin/rejected` | The rejected rows themselves |
| `POST /admin/ingest` | Load the export again (only for the organisation it belongs to) |
| `GET /health`, `GET /ready` | Is the service up, and can it reach the database |

Every request except the health checks needs an `X-API-Key` header. Each key belongs to one
organisation, so you can only ever see that organisation's members.

## Assumptions

- Two rows are the same person if they have the same `member_key`. Rows with a missing or
  badly formed key are set aside for review instead of being merged, because joining two
  different people's records is worse than leaving a duplicate.
- When rows for the same person disagree, the one with the most recent `last_contact_at` wins,
  no matter which arrived first. Times are converted to UTC before comparing. The older rows
  are kept, so nothing is lost. The one exception is a reported death: once any row reports
  one, a newer row can't undo it.
- A row dated after the export date (11 December 2026) can't be right, so it's set aside for
  review.
- Opt-out values `Y`, `yes`, `TRUE` and `1` mean the member opted out. `N`, `no`, `0` and
  `false` mean they didn't. If the value is blank, we don't know, so we don't call them.
- Members who have died, opted out, or have an unknown opt-out are kept off the call list. They
  appear separately with the reason, so nobody disappears without explanation.
- The call list puts members with both gaps open first, then higher risk scores, then people we
  haven't contacted in the longest time (or ever).
- When a call result is saved, it becomes the member's latest contact. If someone asks to opt
  out on a call, that stays in place even if later data from Atlasyn says otherwise.
- Care gaps come from Atlasyn as they are. Recent claims are shown on the member's record for
  context, but they never close a gap.
- The API address in the docs is a placeholder and there was no access token, so the service
  reads the export files instead. They're exact copies of what the API returns.

## Problems found in the data

- The export has 112 members, not the plan's 50,000. Every one of them has an open gap, so this
  is the outreach list, not the full membership.
- Two members have a last contact date of 20 December 2026, after the export was taken. Both
  are set aside for review.
- Opt-out is written eight different ways: `N`, `0`, `no`, `Y`, `TRUE`, `1`, `yes`, and blank
  (16 members).
- Times come in three different time zones (`Z`, `-05:00`, `-06:00`). 16 members have never
  been contacted.
- Three members have died but still show open gaps.
- Five phone numbers can't be dialled (`N/A`, `000-000-0000`, `5550100`, `(313) 555-01`, and an
  empty one). 26 numbers are shared between different people, so phone numbers can't be used to
  tell people apart.
- None of the four claims is a blood pressure reading or an eye exam, so none of them would
  close a gap anyway.
- No member appears twice in the export, so the merging is tested with made-up test data and by
  loading the same export twice.

In the end: 110 member records, 2 rows set aside, 83 members to call, and 27 left off the list
(3 deceased, 10 opted out, 14 with unknown opt-out).

## What I cut

- **Regular automatic updates.** The plan was to pull new data every few minutes. Right now the
  service only loads data when it starts or when someone calls `POST /admin/ingest`. Atlasyn's
  API also has no way to ask for only the records that changed.
- **A metrics endpoint** (optional in the brief). Load history and counts are in
  `/admin/status`, but there's no endpoint for monitoring tools.
- **A history of merges** (optional in the brief). Every row from Atlasyn and every saved call
  result is kept, but the service doesn't record which row replaced which over time.
