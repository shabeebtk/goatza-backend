"""
Send the enquiry follow-up reminders that are due — each to the member who set
it, or to every holder of enquiries.manage when that member can no longer
handle enquiries (apps/enquiries/services/follow_up_service.py has the rule).

Beat runs it every 10 minutes (``enquiries.send_follow_up_reminders``). Run it
by hand:

    python manage.py send_enquiry_follow_ups

SAFE TO RUN TWICE: each reminder is claimed by a conditional UPDATE before
anyone is told, so a second run finds nothing left to claim.
"""

from django.core.management.base import BaseCommand

from apps.enquiries.services.follow_up_service import send_due_follow_ups


class Command(BaseCommand):
    help = "Send the enquiry follow-up reminders that are due (every 10 minutes)."

    def handle(self, *args, **options):
        sent = send_due_follow_ups()
        self.stdout.write(self.style.SUCCESS(f"Enquiry follow-ups sent: {sent}"))
