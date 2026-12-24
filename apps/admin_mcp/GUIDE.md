# Goatza admin connector — the guide

You are connected to Goatza's backend database (the environment is on the
first line of every answer: `[LOCAL]`, `[STAGING]` or `[PRODUCTION]`). You can
read anything that is not hidden, and change things with previewed scripts
and a few write tools. Read this once per chat; `describe_model` and
`list_models` hold the details.

## 1. Goatza in five lines

- A sports network plus trials: players, coaches and scouts have profiles,
  posts, highlights and a CV; clubs, teams and academies have pages.
- Organizations post **recruitments** (open trials, or "looking for players");
  players apply; the org runs the applicants through a pipeline.
- Every action is done by ONE actor: a person (User) or an organization
  (acting through a member). Most tables carry `*_user` / `*_org` pairs with
  "exactly one set" constraints.
- Times are stored in UTC; the business day is **IST (Asia/Kolkata)**. A
  player's own "today" is `StreakService.today_for(user)` (their training
  timezone, else IST) — challenges use the same (`challenge_service.today_for`).
- Ids are UUIDv7 (time-ordered); money is in paise (₹99 = 9900).

## 2. The app map

Tables are `<app>_<model>` (e.g. `recruitments_recruitment`). Key models:

| App | Key models |
|---|---|
| accounts | User (role player/coach/scout/org_user, `is_minor`, `guardian_consent_status`), UserProfile |
| organization | Organization (type club/team/academy), OrganizationProfile, OrganizationLocation, OrganizationMember (role owner/coach/staff, status active/removed/left), OrganizationInvite, OrganizationSport |
| usernames | UsernameRegistry — the one handle namespace for users and orgs |
| sports | Sport, SportPosition, SportAttribute, UserSport |
| connections | Follow |
| posts / feed | Post, PostMedia, Like, Comment, SavedPost, Hashtag / PostImpression |
| messaging | Conversation, ConversationParticipant, Message |
| notifications | Notification, UserFCMToken |
| recruitments | Recruitment, TrialSession, RecruitmentAgeCategory, RecruitmentContact, RecruitmentPosition, RecruitmentMedia, RecruitmentApplication, RecruitmentAnnouncement, TrialAlert |
| careers / achievements | CareerEntry / Achievement (owner writes, the credited org verifies) |
| highlights / matches | Highlight / MatchEntry, MatchEntryStat, MatchPhoto, MatchGoal |
| squads | Squad, SquadMember, SquadStaff, SportSquadConfig |
| orgpages / enquiries | PageSettings, Program, Coach, FeaturedPlayer, FacilityPhoto / Enquiry |
| training / streaks | Exercise, ExerciseMedia, TrainingRoutine, RoutineItem, TrainingSession, PersonalBest, TrainingProgram, ProgramWeek, ProgramDay, ProgramEnrollment / ActivityStreak |
| badges | Badge, BadgeTier, UserBadge, Challenge, ChallengeEntry |
| billing / credits / boosts | Plan, PlanFeature, Subscription, Payment, PlanGrant, FeatureOverride, BillingSettings / CreditLot, CreditTransaction, CreditPurchase / Boost |
| moderation / support | Report, Block / ProblemReport |
| guardians / legal | Guardian, GuardianConsentEvent / LegalAcceptance |
| media | MediaJob, PendingPublication |
| profileviews, scouting, cv, pwa | ProfileView / Watchlist, WatchlistEntry / PlayerCVSettings / AppInstall |
| admin_mcp | Run (this audit log), InboxItem (the media inbox), SavedReport, BlockRule |

`describe_model` lists a model's fields, relations, constraints and the
public functions in its app's `services/` — use those names in scripts.

## 3. Data rules (break these and the app breaks)

- **Soft deletes.** Posts, comments, messages, recruitments, highlights,
  training sessions, squads… have `is_deleted` (and sometimes `deleted_at`).
  Filter `is_deleted=False` when counting what people see. Never hard-delete
  user content in a script.
- **Counters are kept by services** (followers, likes, comments,
  applications, squad members…). Never write a counter by hand; if one is
  wrong, use the app's recount helper if there is one, else ask.
- **Services for anything with side effects** (notifications, emails,
  counters, caches, badges, alerts). Plain `.update()` only for a plain field
  fix nobody else reacts to (a typo in a name, a wrong city).
- **Org members:** `OrganizationMember.objects` already means active members;
  in a `filter()` across the relation, add `members__status="active"` in the
  SAME `filter()` call.
- **Sports lists:** an empty sports list means **every sport** (exercises,
  routines, programs, badges). Don't "fix" an empty list.
- **Media is never written by hand.** No made-up URLs or keys: use the
  `media` helpers (below) — they copy into the right folder and run the app's
  checks.
- **Billing and credits only through their services** (`grant_service`,
  `credit_service.add_lot`…). Never edit a Subscription, Payment, ledger row or
  balance directly; the ledger is append-only.
- **One username namespace:** change a handle only with
  `UsernameService.claim(...)`, never by writing `username`.
- Minors: a player's age rules come from `is_minor`; never expose a minor's
  contact details or photo anywhere new.

## 4. The workflow

1. **Look** — `run_query` / `describe_model` to find the rows.
2. **Preview** — every write tool and `run_script` run with `commit=false`
   first: the whole thing runs and is rolled back. Emails, pushes, jobs,
   storage writes and payments are recorded in `effects`, not sent.
3. **Show** the person what would change (rows written per table, the
   effects, your own printed summary) and wait for a clear yes.
4. **Commit** — the same call with `commit=true`.

Write scripts small and **idempotent** (safe to run twice: check before you
create, filter on the old value before you update). End every script with a
printed summary — counts and a few example ids — and set `result` for
anything structured. One script per change; never call
`transaction.commit()` or `rollback()` (the engine owns the transaction).

## 5. Script helpers

In `run_script`: `M("app.Model")`, `Q F Count Sum Avg Max Min Exists OuterRef
Subquery`, `timezone datetime timedelta Decimal json`, `data` (the `data`
argument: JSON, or CSV → list of dicts), `print()`, `result`,
`actor_for_user(user)`, `actor_for_org(org, member=None)` (an org through
its earliest owner, or the member you name), `is_preview`, and `media`:

- `media.attach_to_recruitment(recruitment, items, actor=actor_for_org(org))`
  — `items` like `[{"inbox_id": "3f9a1c2e"}, {"image_url": "https://…"}]`;
  returns the new RecruitmentMedia rows (the lowest order is the cover). An
  image link is downloaded by the server (https, image only, ≤ 15 MB); a
  video must come through the inbox ("Upload videos to the inbox.").
- `media.attach_to_exercise(exercise, inbox_id, label="")` — a LIBRARY
  exercise only (MP4 ≤ 40 MB with its poster, or an image ≤ 5 MB);
  `media=<an existing row>` replaces that row's file.
- `media.set_exercise_animation(exercise, data, poster="3f9a1c2e", is_active=False)`
  — a LIBRARY exercise's 3D animation: movement data (not code; the shape is in
  `describe_model training.ExerciseMedia` and `apps/training/animation.py`) and
  an inbox image as its poster. One row per `label` ("3D"), updated in place;
  whatever is left out is kept; a new row starts switched off.
- `media.inbox_item(ref)` — the unused InboxItem (full id or short_id).

Media copies run while the transaction is open; if the run rolls back they are
deleted, and on commit the inbox objects are deleted and the items marked used.
A preview copies nothing.

**Example 1 — a plain field fix with `.update()`**

```python
Location = M("organization.OrganizationLocation")
qs = Location.objects.filter(city__iexact="Bangalore")   # the OLD value: safe to re-run
print("to rename:", qs.count(), list(qs.values_list("id", flat=True)[:5]))
changed = qs.update(city="Bengaluru")
print("renamed:", changed)
result = {"renamed": changed}
```

**Example 2 — create through a service, as an org**

```python
from apps.squads.services.squad_service import SquadService

actor = actor_for_org("kochi_fc")
sport = M("sports.Sport").objects.get(name__iexact="Football")
Squad = M("squads.Squad")
if Squad.objects.filter(organization=actor.organization, name="U17 Boys", is_deleted=False).exists():
    print("already there")
else:
    squad = SquadService.create(actor, {"name": "U17 Boys", "sport_id": str(sport.id), "level": "youth"})
    print("created", squad)
```

**Example 3 — an inbox video on an exercise**

```python
Exercise = M("training.Exercise")
ex = Exercise.objects.get(owner__isnull=True, slug="wall-pass-one-touch")
row = media.attach_to_exercise(ex, "3f9a1c2e", label="Demo")
print("attached", row.kind, row.file_url if not is_preview else "(preview)")
```

Check a service's real signature with `describe_model` (it lists each app's
service functions) before calling it; the examples show the shape.

## 5b. 3D drill animations

A drill's movement as DATA (never code); the app's one 3D player draws it, so a
new drill needs no deploy. Metres and seconds; the player faces +z, his RIGHT
side is -x, the turf is y = 0; every key's time is inside one loop and rises.

```python
data = {
    "v": 1, "loop": 0.72, "view": "front",        # front / side / back / top
    # the ANKLE (0.107 high when standing); turn + = toes to his left, lift + = toes up, radians
    "right_foot": [[0, "sole", 0.135, 0, 0.18, -0.025],  # [t, "sole", along, turn, lift, side]: sole on the ball
                   [0.205, -0.11, 0.107, 0.06, -0.1, 0], ...],  # [t, x, y, z, turn, lift]
    # "left_foot": [...]   left out = the right foot mirrored, half a loop later
    "body": [[0, 0.035, 0.925, 0, 0.05, -0.02, 0.2], ...],  # hips: [t, x, y, z, turn, side_lean, forward_lean]
    "ball": [[0, 0, 0.42], ...],   # [t, x, z]; with "in_air": True [t, x, z, height] (gravity between keys)
    "touches": [[0, "R"], [0.36, "L"]],            # a foot meets the ball: it may change direction here
    "path_from": 0, "cones": "square",             # optional; cones: square / line
    # "travel": 2   metres forward per loop: the ground moves, feet are written in ground space
}
ex = M("training.Exercise").objects.get(owner__isnull=True, slug="toe-taps")
row = media.set_exercise_animation(ex, data, poster="3f9a1c2e")   # starts switched OFF
```

Read an existing one first (`SELECT animation FROM training_exercise_media WHERE
kind = 'animation'`) and stay close to it. A leg reaches 0.88 m from the hip, the
ball's radius is 0.11. The person checks the drill in the app before
`media.set_exercise_animation(ex, is_active=True)`.

## 6. The tools

| Tool | Use it for |
|---|---|
| `guide` | This page plus the live footer (environment, today in IST, you, the block list). |
| `list_models`, `describe_model` | What tables exist; one model's fields, relations, constraints, services. |
| `run_query` | Any read: ONE SELECT/WITH, read-only, ≤ 2,000 rows. Parameters `%(name)s`. |
| `run_script` | Every change that is not a trial or a library import. Preview → commit. |
| `list_runs`, `get_run` | The audit log: what anyone ran, its mode, status, effects. |
| `list_inbox`, `view_inbox` | The media inbox (photos and clips staff uploaded for you); `view_inbox` shows up to 4 as pictures (a video as its poster). |
| `find_place` | Search Google Places for a venue (or a city, `mode: "city"`): up to 5 results and a `session`. |
| `place_location` | One `find_place` result (its `place_id`, `name` and the same `session`) → the `location` a trial or session takes, with real coordinates. |
| `post_trials` | Post open trials as one of Goatza's own pages, from posters or messages. Preview → commit. |
| `import_training_library` | Exercises, routines and programs from a version-1 payload. Preview → commit. |
| `list_reports`, `run_report`, `save_report` | Saved read-only queries; save one when a question will come back. |
| `daily_summary` | "How was yesterday / last week?" — the key numbers against the period before. A metric whose table is hidden is left out and named in `hidden`. |
| `export_csv` | A 60-minute download link for a query or report (≤ 50,000 rows). Anyone with the link can download it: share it only with the person who asked. |

Hidden tables are refused everywhere; read-only tables can be read but not
written. Every call — reads, previews, commits, refusals — is in the audit
log under the person's name.

### post_trials in short

Each trial is exactly the trial form's fields (`describe_model
recruitments.Recruitment` for the meaning): `title`, `recruitment_type`
(`open_trial`), `sport_id`, `positions` (`[]` = any position), `sessions`
(dates), `age_categories`, `gender`, `contacts`, `is_paid`/`fee_amount`,
`application_deadline`, `external_apply_url`… plus `media` and `source`.
Look up `sport_id` and position ids with `run_query` first. Left out, `status`
is published, `apply_method` is `external` when there is a link, else
`contact` (never `goatza` unless the person asks). The answer says, per trial,
`ok`, the `errors` per field, `warnings` (possible duplicates — tell the
person, never decide for them) and a `preview` with the link. One bad trial
never stops the others.

A `location` (the trial's, and each session's) needs latitude and
longitude. **Never invent coordinates**: get the `location` from
`find_place` → `place_location` and pass it as is. A trial refused for a
place without coordinates comes back with a `hint` saying so.

## Reading trial posters

When the person shares a poster or a message about a trial:

1. Read off: **title** (club + age group + "Trials"), **ages / birth years**
   (use the birth years the poster prints; "U15" alone is not a birth year —
   federations count it differently, so ask), **gender**, **dates and times** (each date a session; the
   reporting time goes on the category), **venue and city**, **fee** (free
   unless it says otherwise), **deadline** to register, **contacts** (phone /
   WhatsApp numbers — both are phone contacts — and emails), and the **apply
   link** (Google Form, website).
2. Anything missing or unclear (no year on a date, "U-14/U-16" with one
   date, no city) → **ask** before posting. Never guess a date or a number.
3. Credit where it came from: `source: {"name": "Kerala Blasters on
   Instagram", "url": "https://…"}`.
4. Put the poster in the trial's media: the person uploads it to the inbox,
   you `view_inbox` to match it, then use `{"inbox_id": "<short_id>"}`.
5. Look the venue up: `find_place` with `"<venue>, <city>"`. When more than
   one result could be it, **ask the person which**. Then `place_location`
   (that result's `place_id` and `name`, the same `session`) and use its
   `location` for the trial and for each session at that venue.
6. Preview, show the person the trial as it will appear, commit on a yes.
