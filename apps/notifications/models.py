from django.db import models
from shared.models import BaseUUIDModel
from apps.accounts.models import User
from apps.organization.models import Organization
from django.db.models import Q

# Create your models here.

class Notification(BaseUUIDModel):

    class Type(models.TextChoices):
        FOLLOW = "follow", "Follow"
        FOLLOW_BACK = "follow_back", "Follow Back"
        LIKE = "like", "Like"
        COMMENT = "comment", "Comment"
        MENTION = "mention", "Mention"
        RECRUITMENT_APPLICATION = "recruitment_application", "Recruitment Application"
        RECRUITMENT_APPLICATION_STATUS = "recruitment_application_status", "Recruitment Application Status"
        # An org speaking to the people on ONE recruitment. Written by the
        # announcement outbox drain, never by a request.
        RECRUITMENT_ANNOUNCEMENT = "recruitment_announcement", "Recruitment Announcement"
        # The club deleted a recruitment somebody was still waiting on. Written
        # by the recruitments.notify_removed task, with the club's note in data.
        RECRUITMENT_REMOVED = "recruitment_removed", "Recruitment Removed"
        # The evening before. Written by send_trial_reminders, never by
        # a request.
        TRIAL_REMINDER = "trial_reminder", "Trial Reminder"
        # A club published a trial that fits this player: the instant alert
        # (Pro, person.instant_trial_alerts). Written by the
        # recruitments.match_trial_alerts task, with the club as actor_org.
        TRIAL_MATCH = "trial_match", "Trial Match"
        # PLATFORM notification, like moderation_warning: the evening summary
        # of the day's matching trials. Written by send_trial_digests.
        TRIAL_DIGEST = "trial_digest", "Trial Digest"
        MESSAGE = "message", "Message"
        CAREER_VERIFICATION_REQUEST = "career_verification_request", "Career Verification Request"
        CAREER_VERIFIED = "career_verified", "Career Verified"
        CAREER_REJECTED = "career_rejected", "Career Rejected"
        CAREER_ADD_PROMPT = "career_add_prompt", "Career Add Prompt"
        ACHIEVEMENT_VERIFICATION_REQUEST = "achievement_verification_request", "Achievement Verification Request"
        ACHIEVEMENT_VERIFIED = "achievement_verified", "Achievement Verified"
        ACHIEVEMENT_REJECTED = "achievement_rejected", "Achievement Rejected"
        # PLATFORM notification: no actor_user / actor_org. Goatza itself is
        # speaking, and naming the moderator who decided would hand the warned
        # account someone to retaliate against.
        MODERATION_WARNING = "moderation_warning", "Moderation Warning"
        # PLATFORM notification, like the warning above: a post or highlight
        # the server was holding while its media converted could not be
        # published (apps/media PublicationService). The author has probably
        # left the app, so this is the only way they find out.
        PUBLICATION_FAILED = "publication_failed", "Publication Failed"
        # Organization members. Every one goes to a person (recipient_user), not
        # to the org: the audience is one member or the managers, and an org's
        # own inbox is read by everyone acting as it.
        ORG_INVITE = "org_invite", "Organization Invite"
        ORG_INVITE_ACCEPTED = "org_invite_accepted", "Organization Invite Accepted"
        ORG_INVITE_DECLINED = "org_invite_declined", "Organization Invite Declined"
        ORG_MEMBER_REMOVED = "org_member_removed", "Organization Member Removed"
        ORG_ROLE_CHANGED = "org_role_changed", "Organization Role Changed"
        ORG_OWNER_CHANGED = "org_owner_changed", "Organization Owner Changed"
        # Squads (apps/squads). Same rule as the org-member types above: every
        # one goes to a PERSON (recipient_user), with the club as actor_org so
        # the card shows its logo. Copy comes from `data` alone (squad_copy).
        SQUAD_JOIN_REQUEST = "squad_join_request", "Squad Join Request"
        SQUAD_INVITE = "squad_invite", "Squad Invite"
        SQUAD_REQUEST_APPROVED = "squad_request_approved", "Squad Request Approved"
        SQUAD_REQUEST_DECLINED = "squad_request_declined", "Squad Request Declined"
        SQUAD_INVITE_ACCEPTED = "squad_invite_accepted", "Squad Invite Accepted"
        SQUAD_MEMBER_REMOVED = "squad_member_removed", "Squad Member Removed"
        SQUAD_MEMBER_MOVED = "squad_member_moved", "Squad Member Moved"
        # Enquiries (apps/enquiries): a new lead from the org page's form, to
        # each person holding enquiries.manage, with the org as actor_org.
        # Copy comes from `data` alone (enquiry_copy).
        ENQUIRY_RECEIVED = "enquiry_received", "Enquiry Received"
        # A follow-up reminder a member set on an enquiry is due (Pro,
        # org.enquiry_tools). To that PERSON (or every enquiries.manage holder
        # when they can no longer handle enquiries), actor_org = the org.
        # Copy comes from `data` alone (enquiry_follow_up_copy).
        ENQUIRY_FOLLOW_UP = "enquiry_follow_up", "Enquiry Follow-up"
        # Boosts (apps/boosts). PROMOTED_TRIAL: a club boosted a trial that
        # fits this player, the boost's ONE push (boosts.push_trial), with the
        # club as actor_org; "Promoted" is always in its text. BOOST_ENDED /
        # BOOST_STOPPED: to the PERSON who should hear about a boost (its
        # owner; for an org, who started it or the billing.manage members),
        # with the org as actor_org for an org's boost and no actor for a
        # person's. Copy comes from `data` alone (boost_*_copy).
        PROMOTED_TRIAL = "promoted_trial", "Promoted Trial"
        BOOST_ENDED = "boost_ended", "Boost Ended"
        BOOST_STOPPED = "boost_stopped", "Boost Stopped"
        # Training (apps/training). PLATFORM notifications, like trial_digest:
        # no actor, to the PERSON. TRAINING_REMINDER: their own reminder at
        # the days and time they chose (training.send_reminders).
        # STREAK_AT_RISK: Sunday evening, local time, when a streak of 2+
        # weeks has nothing this week yet (training.streak_nudges). Copy comes
        # from `data` alone (training_reminder_copy / streak_at_risk_copy).
        TRAINING_REMINDER = "training_reminder", "Training Reminder"
        STREAK_AT_RISK = "streak_at_risk", "Streak At Risk"
        # Badges (apps/badges). PLATFORM-voiced, to the PERSON, IN-APP ONLY:
        # no push (the session screen already shows a badge earned there; the
        # list is the record). One per (player, badge, tier): the dedup key.
        # Copy from `data` alone (badge_earned_copy).
        BADGE_EARNED = "badge_earned", "Badge Earned"
        # Match diary (apps/matches). PLATFORM-voiced, to the PERSON: two
        # hours after one of their fixtures kicked off, to add the result
        # (matches.send_result_reminders). One per fixture, stamped on the
        # entry. Copy from `data` alone (match_result_reminder_copy).
        MATCH_RESULT_REMINDER = "match_result_reminder", "Match Result Reminder"
        # future:
        # TRIAL = "trial"
        

    # WHO RECEIVES
    recipient_user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="notifications"
    )

    recipient_org = models.ForeignKey(
        Organization,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="notifications"
    )

    # WHO TRIGGERED
    actor_user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="triggered_notifications"
    )

    actor_org = models.ForeignKey(
        Organization,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="triggered_notifications"
    )

    # TYPE
    #
    # 40, not 30: "achievement_verification_request" is 32 and no longer fits
    # the width "recruitment_application_status" (30) used to set.
    type = models.CharField(max_length=40, choices=Type.choices)

    # TARGET OBJECTS
    post = models.ForeignKey(
        "posts.Post",
        null=True,
        blank=True,
        on_delete=models.CASCADE
    )

    comment = models.ForeignKey(
        "posts.Comment",
        null=True,
        blank=True,
        on_delete=models.CASCADE
    )

    recruitment = models.ForeignKey(
        "recruitments.Recruitment",
        null=True,
        blank=True,
        on_delete=models.CASCADE
    )
    # Career entries are HARD deleted (structured profile data, not content), so
    # the FK is what keeps a removed entry from leaving orphan notifications
    # deep-linking to a dead id.
    career_entry = models.ForeignKey(
        "careers.CareerEntry",
        null=True,
        blank=True,
        on_delete=models.CASCADE
    )
    # Same story for achievements: hard deleted structured profile data, so the
    # CASCADE is what stops a removed award leaving orphan notifications deep-
    # linking to a dead id.
    achievement = models.ForeignKey(
        "achievements.Achievement",
        null=True,
        blank=True,
        on_delete=models.CASCADE
    )

    data = models.JSONField(default=dict, blank=True)

    # STATE
    is_read = models.BooleanField(default=False)

    # soft delete 
    is_deleted = models.BooleanField(default=False)

    # GROUPING KEY 
    group_key = models.CharField(max_length=255, blank=True, db_index=True)

    # DEDUP KEY 
    dedup_key = models.CharField(max_length=255, blank=True, null=True, unique=True)

    # batching support 
    is_batched = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "notifications"

        indexes = [
            models.Index(fields=["recipient_user", "-created_at"]),
            models.Index(fields=["recipient_org", "-created_at"]),
            models.Index(fields=["is_read"]),
            models.Index(fields=["type"]),
        ]

        constraints = [
            # recipient must be one
            models.CheckConstraint(
                condition=(
                    Q(recipient_user__isnull=False, recipient_org__isnull=True) |
                    Q(recipient_user__isnull=True, recipient_org__isnull=False)
                ),
                name="notification_recipient_user_or_org"
            ),

            # AT MOST one actor.
            #
            # The all-null branch is for PLATFORM notifications — a moderation
            # warning is sent by Goatza, not by a person or a club, and there
            # is no identity to put in either column. Stamping the acting
            # moderator there instead would leak who made the call to the
            # account being warned.
            models.CheckConstraint(
                condition=(
                    Q(actor_user__isnull=False, actor_org__isnull=True) |
                    Q(actor_user__isnull=True, actor_org__isnull=False) |
                    Q(actor_user__isnull=True, actor_org__isnull=True)
                ),
                name="notification_actor_user_or_org"
            ),
        ]

    def __str__(self):
        return f"{self.type} -> {self.id}"
    


class UserFCMToken(BaseUUIDModel):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="fcm_tokens"
    )

    token = models.CharField(max_length=255, unique=True)

    device_type = models.CharField(
        max_length=20,
        blank=True,
        null=True
    )  # web / android / ios

    device_name = models.CharField(
        max_length=500,
        blank=True,
        null=True
    )  # Chrome / iPhone / etc

    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user}  --> {self.token}"