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
side is -x, the turf is y = 0; angles are radians; every key's time is inside one
loop and rises. New drills use `"v": 2`.

```python
data = {
    "v": 2, "loop": 2.2, "view": "back",           # opens on front / side / back / top
    # the ANKLE (0.107 high when standing): [t, x, y, z, turn, lift] or with a 7th value, roll.
    # turn + = toes to his left, lift + = toes up. The sole on the ball: [t, "sole", along, turn, lift, side]
    "right_foot": [[0, -0.16, 0.107, 0.12, -0.12, 0], ...],
    "left_foot": "alternate",                       # or "same", or its own keys. Left out = "alternate":
                                                    # the right foot mirrored, half a loop later
    # the hips: [t, x, y, z, turn, side_lean, forward_lean, twist, hip_pitch, hip_roll] (the last three optional)
    "body": [[0, 0.02, 0.925, 0.04, 0, 0, 0.16], ...],   # standing: y 0.95
    # the WRIST: [t, x, y, z] in the hall, [t, "body", x, y, z] from the middle of the chest, [t, "free"].
    "right_hand": [[0, "body", -0.24, -0.3, 0.05], ...], "left_hand": "same",   # left out = arms swing by themselves
    "elbows": "auto", "look": "ball",               # auto/out/back/down/up; "ball", "ahead" or [x, y, z]
    # each ball key says how it goes on: [t, x, z] rolls, [t, x, z, y] flies, [t, "hands"], [t, "hands", 1]
    # (held by the first of others), [t, "gone"] (out of the picture). A kick off the turf needs both:
    "ball": [[0, 0, 0.4], [0.39, 0, 0.4], [0.4, 0, 0.4, 0.11], [0.8, 0.5, 5, 1.4], ...],
    "touches": [[0.4, "R"], [0.8, "bounce"]],       # where it may turn sharply: R, L, right_thigh, left_thigh,
                                                    # head, chest, right_hand, left_hand, bounce (wall, post)
    "path_from": 0,                                 # draw the ball's path; left out = none
    "travel": 0,                                    # metres per loop the ground moves under him, forward or [x, z];
                                                    # feet are then in ground space: z on the turf + speed * t
    "props": [{"type": "wall", "at": [0, 3], "width": 2.2, "height": 0.9}],
    "others": [{"at": [0, 2.5], "turn": 3.1416}],   # up to 3 more players, in their own space; they stand easy
                                                    # unless given right_foot, left_foot, body, hands
    "camera": {"at": [0, 0.82, 0.7], "fit": [2.3, 2.15],     # the middle, and the metres that must fit [wide, high]
               "side": {"at": [0, 0.8, 1.25], "fit": [3.5, 2]}},   # another frame for the side view of a long drill;
                                                    # "follow": True goes with him
}
ex = M("training.Exercise").objects.get(owner__isnull=True, slug="one-touch-wall-passes")
row = media.set_exercise_animation(ex, data, poster="3f9a1c2e")   # starts switched OFF; poster can come later
```

**Props.** `at` is `[x, z]` on the turf or `[x, y, z]`; all take `turn`, `tilt`, `roll`,
`colour` (white black grey green orange yellow red blue wood), `repeat: {"count", "step": [x, z]}`,
`keys: [[t, x, y, z, turn, tilt, roll]]` (it moves) and `hold` (right_hand, left_hand, hands, shoulders,
chest, hips, right_foot, left_foot). A goal and a wall are open towards -z, so one in front of him needs no turn.

| Type | Sizes |
|---|---|
| cone, tall_cone, pole, flag, dummy (a mannequin to beat), ring | radius, height; flag also width |
| hurdle, goal, wall (rebound board) | width, height; goal also depth |
| ladder | count, gap, width: starts at `at`, runs along +z |
| ball | a spare one |
| box, bench, mat, pullup_bar | width, height, depth / length |
| dumbbell, barbell, kettlebell, medicine_ball | length, radius |
| band | `from`, `to`: a hold name or `[x, y, z]`; stretched between them every frame |
| skipping_rope | `turns` per loop; under his feet at t = 0 |
| block, cylinder, sphere, rod | anything without a name: width/height/depth, radius, `from`/`to` |
| line, circle, zone | on the turf: `points`, width, `dashed`, `arrow`; radius; width × depth |

**Rules of thumb.** Keep it physical: a leg reaches 0.88 m from the hip and an arm 0.54 m from the
shoulder; the ball's radius is 0.11 and the inside of the foot meets it with the ankle 0.155 behind its
middle; the first and the last pose join up. Lying down: `forward_lean` AND `hip_pitch` about 1.5 (face down)
or -1.5 (on his back), hips 0.13 to 0.3 high, on his toes `lift` -1.3 with the ankle 0.17 high. Hands flat on
the floor: y 0.05. In a drill where the ground moves, whatever stands on it must repeat every `travel` metres.

**The flow.** Read one or two existing drills that are close and start from them
(`SELECT e.slug, m.animation FROM training_exercise_media m JOIN training_exercises e ON e.id = m.exercise_id
WHERE m.kind = 'animation'`): squats, sprints, wall passes, shots, ladder and plank show most of the kit. Preview
(the check answers with a sentence), commit switched off, and give the person the link
(`https://goatza.com/training/exercises/<id>`): a staff account sees a drill that is off, marked "Not live yet",
and players don't. You can't see it from here, so ask how it looks. Then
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
