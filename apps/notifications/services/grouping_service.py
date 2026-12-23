from collections import defaultdict
from apps.posts.serializers.posts_serializers import PostMiniSerializer
from apps.notifications.services.deeplink_service import build_notification_url
from apps.notifications.services.notification_service import (
    ACHIEVEMENT_DECISION_COPY,
    CAREER_DECISION_COPY,
    MESSAGE_SHARE_NOUN,
    ORG_MEMBER_TYPES,
    PUBLICATION_FAILED_TITLES,
    RECRUITMENT_STATUS_COPY,
    RECRUITMENT_STATUS_COPY_DEFAULT,
    SQUAD_TYPES,
    boost_ended_copy,
    boost_stopped_list_text,
    enquiry_copy,
    enquiry_follow_up_copy,
    org_member_copy,
    promoted_trial_copy,
    squad_copy,
    trial_digest_copy,
    match_result_reminder_copy,
    training_reminder_copy,
    streak_at_risk_copy,
    badge_earned_copy,
    trial_match_copy,
)


def _squad_request_others(items) -> int:
    """
    How many MORE players asked, for a grouped squad_join_request row. Counted
    from `data`, not from the actors: every squad row's actor is the club. A
    player who withdrew and asked again is still one player.
    """
    players = {
        (n.data or {}).get("player_id") or (n.data or {}).get("player_name")
        for n in items
    }
    players.discard(None)
    players.discard("")
    return max(0, len(players) - 1)


def _badge_group_text(items) -> str:
    """
    The list line for SEVERAL badge_earned rows (one evaluation run's
    group_key), newest first: "You earned 2 badges · Committed · Silver, First
    match · Bronze", and from 3 on "… and 3 more". Each "{name} · {Tier}" is
    badge_earned_copy's body, so the grouped line and the single one ("Badge
    earned · Committed · Silver") can't drift apart.
    """
    bodies = [badge_earned_copy(n.data or {})[1] for n in items]
    line = f"You earned {len(items)} badges · {', '.join(bodies[:2])}"
    more = len(items) - 2
    return f"{line} and {more} more" if more > 0 else line


class NotificationGroupingService:

    @staticmethod
    def group_notifications(notifications):
        grouped = defaultdict(list)

        # STEP 1: group
        for notif in notifications:
            key = notif.group_key or f"{notif.type}:{notif.id}"
            grouped[key].append(notif)

        result = []

        # STEP 2: build grouped response
        for _, items in grouped.items():
            items_sorted = sorted(items, key=lambda x: x.created_at, reverse=True)

            primary = items_sorted[0]

            actors = [
                NotificationGroupingService._get_actor_data(n)
                for n in items_sorted
            ]

            result.append(
                NotificationGroupingService._build_group_response(
                    primary,
                    actors,
                    items_sorted
                )
            )

        # STEP 3: sort groups
        result.sort(key=lambda x: x["created_at"], reverse=True)

        return result

    # ----------------------------------------

    @staticmethod
    def _get_actor_data(notification):
        # `type` follows PostMiniSerializer.get_author(): "user" /
        # "organization", the same two words the actor headers use.
        if notification.actor_user:
            return {
                "id": str(notification.actor_user.id),
                "name": notification.actor_user.profile_name,
                "username": notification.actor_user.username,
                "avatar": getattr(notification.actor_user.profile, "profile_photo", None),
                "type": "user",
            }

        if notification.actor_org:
            return {
                "id": str(notification.actor_org.id),
                "name": notification.actor_org.name,
                "username": str(notification.actor_org.username),
                "avatar": getattr(notification.actor_org.profile, "logo", None),
                "type": "organization",
            }

        return None

    # ----------------------------------------

        
    @staticmethod
    def _build_group_response(primary, actors, items):
        total_count = len(items)

        # Distinct PEOPLE, newest first. Types that dedup per actor (like,
        # follow, recruitment_application) can never repeat one, but types that
        # legitimately can — a player sending two career verification requests
        # to the same club, someone commenting twice — would otherwise render
        # as "Alice, Alice listed you on their career".
        seen_actor_ids = set()
        distinct_actors = []
        for actor in actors:
            if not actor:
                continue
            actor_id = actor.get("id")
            if actor_id in seen_actor_ids:
                continue
            seen_actor_ids.add(actor_id)
            distinct_actors.append(actor)

        top_actors = distinct_actors[:2]
        # "and N others" counts PEOPLE, not rows — two comments from one person
        # is still one person. `message` is the exception and uses total_count
        # directly (see _build_text), because there it means "N more things".
        others_count = max(0, len(distinct_actors) - len(top_actors))

        # The club is the actor on every squad row, so "and N others" counts
        # the players in `data` instead.
        if primary.type == "squad_join_request":
            others_count = _squad_request_others(items)

        # ----------------------------------------
        # RECRUITMENT DATA (applicants notifications)
        # Small inline dict — no heavy serializer. recruitment is select_related
        # on the list queryset, so this touches no extra query.
        # ----------------------------------------
        recruitment_data = None
        if primary.recruitment:
            recruitment_data = {
                "id": str(primary.recruitment.id),
                "title": primary.recruitment.title,
                "status": primary.recruitment.status,
            }

        recruitment_title = (
            recruitment_data["title"]
            if recruitment_data
            else primary.data.get("recruitment_title")
        )

        text = NotificationGroupingService._build_text(
            primary.type,
            top_actors,
            others_count,
            recruitment_title=recruitment_title,
            to_status=primary.data.get("to_status"),
            shared_kind=primary.data.get("shared_kind"),
            entry_title=primary.data.get("entry_title"),
            total_count=total_count,
            publication_target=primary.data.get("target"),
            data=primary.data,
            items=items,
        )

        # The primary row's payload, copied: the count below is for this
        # response only and must never be written back onto the model.
        data = dict(primary.data or {})
        if primary.type == "badge_earned":
            # How many badges the row stands for, so the app can put a count
            # on the tile. `icon` stays the primary's: the newest badge.
            data["badge_count"] = total_count

        # ----------------------------------------
        # POST DATA
        # ----------------------------------------
        post_data = None
        if primary.post:
            post_data = PostMiniSerializer(primary.post).data

        # ----------------------------------------
        # COMMENT DATA
        # ----------------------------------------
        comment_data = None
        if primary.comment:
            comment_data = {
                "id": str(primary.comment.id),
                "text": primary.comment.comment
            }

        # ----------------------------------------
        # CAREER ENTRY DATA
        # Small inline dict like recruitment_data — career_entry is
        # select_related on the list queryset, so this costs no extra query.
        # ----------------------------------------
        career_entry_data = None
        if primary.career_entry:
            career_entry_data = {
                "id": str(primary.career_entry.id),
                "title": primary.career_entry.title,
                "organization_name": primary.career_entry.organization_name,
                "verification_status": primary.career_entry.verification_status,
            }

        return {
            "id": str(primary.id),
            "type": primary.type,
            "text": text,
            "actors": top_actors,
            "others_count": others_count,
            "is_read": all(n.is_read for n in items),
            "created_at": primary.created_at,

            # Where the row opens. Built from the primary row by the same
            # resolver the push payload uses, so a tapped row and the push for
            # the same event can't drift apart. The client navigates to it
            # verbatim — it derives nothing from `type`.
            "url": build_notification_url(primary),
            "actor_type": "organization" if primary.actor_org_id else "user",
            "recipient_type": "organization" if primary.recipient_org_id else "user",

            "post": post_data,
            "comment": comment_data,
            "recruitment": recruitment_data,
            "career_entry": career_entry_data,

            # The primary row's payload, passed through the way
            # NotificationSerializer already does for the ungrouped shape.
            # Some types carry the only copy of an id the client needs to act
            # on here — career_add_prompt's `application_id` is the reason this
            # exists: without it the in-app prompt has no way to call
            # /careers/from-application/<id>.
            "data": data
        }

    # ----------------------------------------

    @staticmethod
    def _build_text(
        notification_type, actors, others_count,
        recruitment_title=None, to_status=None, shared_kind=None,
        entry_title=None, total_count=1, publication_target=None, data=None,
        items=None
    ):
        names = [a["name"] for a in actors if a]

        if notification_type in ORG_MEMBER_TYPES:
            title, body = org_member_copy(notification_type, data or {})
            # The card has no second line, and the role is part of the question
            # an invite asks: "... invited you to join X as Coach".
            return f"{title} {body}" if notification_type == "org_invite" else title

        if notification_type in SQUAD_TYPES:
            # One line on the card. The invite's second line ("Accepting adds
            # …") and the review prompt are push bodies; the card has buttons.
            title, _ = squad_copy(
                notification_type, data or {}, others_count=others_count
            )
            return title

        if notification_type == "enquiry_received":
            # One line on the card: "New enquiry: Aarav, 9 · U12 Football".
            title, body = enquiry_copy(data or {})
            return f"{title}: {body}"

        if notification_type == "enquiry_follow_up":
            # One line on the card: "Follow up: Aarav Menon · U12 Football ·
            # you asked to be reminded".
            title, body = enquiry_follow_up_copy(data or {})
            return f"{title} · {body}"

        if notification_type == "trial_match":
            # One line on the card, the push's two halves joined: "New trial
            # for you — U17 Trial · Kochi FC · Striker · 12 km".
            title, body = trial_match_copy(
                data or {}, names[0] if names else "A club"
            )
            return f"{title} · {body}"

        if notification_type == "promoted_trial":
            # One line, the push's halves joined; "Promoted" is in the body:
            # "Trial near you — U17 Trial · Kochi FC · Promoted · 12 km".
            title, body = promoted_trial_copy(
                data or {}, names[0] if names else "A club"
            )
            return f"{title} · {body}"

        if notification_type == "boost_ended":
            title, body = boost_ended_copy(data or {})
            return f"{title} · {body}"

        if notification_type == "boost_stopped":
            # "{boost title} · {reason} {n} credits are back in your
            # wallet.": the push body, so the row says WHICH boost.
            return boost_stopped_list_text(data or {})

        if notification_type == "training_reminder":
            # Platform-voiced: no actor, no names.
            title, body = training_reminder_copy(data or {})
            return f"{title} · {body}"

        if notification_type == "streak_at_risk":
            title, body = streak_at_risk_copy(data or {})
            return f"{title} · {body}"

        if notification_type == "match_result_reminder":
            title, body = match_result_reminder_copy(data or {})
            return f"{title} · {body}"

        if notification_type == "badge_earned":
            # Platform-voiced: "Badge earned · Committed · Silver", or for one
            # run's group "You earned 3 badges · … and 1 more" (needs every
            # item, newest first; without them it is the single line).
            if items and len(items) > 1:
                return _badge_group_text(items)
            title, body = badge_earned_copy(data or {})
            return f"{title} · {body}"

        if notification_type == "trial_digest":
            # Platform-voiced, like publication_failed: no actor, no names.
            title, body = trial_digest_copy(data or {})
            return f"{title}: {body}"

        if notification_type == "publication_failed":
            # Platform-voiced: no actor, so no names. The reason is in
            # `data.error_message` for the row to show beneath this.
            return PUBLICATION_FAILED_TITLES.get(
                publication_target, PUBLICATION_FAILED_TITLES["post"]
            )

        if notification_type == "like":
            if others_count > 0:
                return f"{', '.join(names)} and {others_count} others liked your post"
            return f"{', '.join(names)} liked your post"

        if notification_type == "comment":
            if others_count > 0:
                return f"{', '.join(names)} and {others_count} others commented on your post"
            return f"{', '.join(names)} commented on your post"

        if notification_type == "mention":
            # Never repeats: PostMention is unique per (post, target), so a
            # group holds exactly one row and there is no "and N others" form
            # to build — same family as follow / recruitment_application.
            return f"{names[0]} mentioned you in a post" if names else "You were mentioned in a post"

        if notification_type == "follow":
            return f"{names[0]} started following you" if names else "You have a new follower"

        if notification_type == "follow_back":
            return f"{names[0]} followed you back"

        if notification_type == "recruitment_application":
            title = recruitment_title or "your recruitment"
            if others_count > 0:
                return f"{', '.join(names)} and {others_count} others applied to {title}"
            return f"{', '.join(names)} applied to {title}"

        if notification_type == "message":
            who = names[0] if names else "Someone"
            # Grouped per conversation, and one sender can share many things —
            # so this counts ROWS, not people, unlike every other type here.
            if total_count > 1:
                return f"{who} shared {total_count} things with you"
            return f"{who} shared {MESSAGE_SHARE_NOUN.get(shared_kind, 'something')} with you"

        if notification_type == "recruitment_removed":
            org = names[0] if names else "The organization"
            return f"{org} removed {recruitment_title or 'a recruitment'}"

        if notification_type == "recruitment_application_status":
            org = names[0] if names else "The organization"
            copy = RECRUITMENT_STATUS_COPY.get(
                to_status, RECRUITMENT_STATUS_COPY_DEFAULT
            )
            return f"{org} {copy['verb']}"

        if notification_type == "career_verification_request":
            # Grouped per org: others_count is how many MORE players are
            # waiting on this club, so the count is the point of the line.
            if others_count > 0:
                return (
                    f"{', '.join(names)} and {others_count} others "
                    f"listed you on their career"
                )
            return f"{', '.join(names)} listed you on their career"

        if notification_type == "achievement_verification_request":
            # Same shape as the career request — grouped per org, so
            # others_count is how many MORE people are waiting on this issuer.
            if others_count > 0:
                return (
                    f"{', '.join(names)} and {others_count} others "
                    f"credited you with an achievement"
                )
            return f"{', '.join(names)} credited you with an achievement"

        if notification_type in CAREER_DECISION_COPY:
            org = names[0] if names else "The organization"
            copy = CAREER_DECISION_COPY[notification_type]
            return f"{org} {copy['verb']}"

        if notification_type in ACHIEVEMENT_DECISION_COPY:
            org = names[0] if names else "The organization"
            copy = ACHIEVEMENT_DECISION_COPY[notification_type]
            return f"{org} {copy['verb']}"

        return "You have a new notification"