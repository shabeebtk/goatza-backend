"""
Shared fixtures for the program tests: the training fixtures plus official
routines and a helper that builds a program week by week.
"""

from apps.training import catalog
from apps.training.models import (
    ProgramDay,
    ProgramDayCompletion,
    ProgramEnrollment,
    ProgramWeek,
    TrainingProgram,
)
from apps.training.tests.base import BASE, TrainingTestBase


def program_url(program=None, suffix=""):
    if program is None:
        return f"{BASE}/programs"
    return f"{BASE}/programs/{getattr(program, 'id', program)}{suffix}"


class ProgramTestBase(TrainingTestBase):

    def setUp(self):
        super().setUp()
        # Football routines (their drills are Football or every sport).
        self.basics = self.official_routine(
            "basics", "Basics", [self.toe_taps, self.squats], sports=[self.football]
        )
        self.speed_day = self.official_routine(
            "speed-day", "Speed day", [self.sprint, self.shots], sports=[self.football]
        )
        # For every sport.
        self.anywhere = self.official_routine("anywhere", "Anywhere", [self.squats])
        # Pro.
        self.pro_routine = self.official_routine(
            "pro-routine", "Pro routine", [self.pro_drill], access=catalog.PRO,
            sports=[self.football],
        )

    def make_program(self, slug, weeks, *, name=None, access=catalog.FREE, sports=None,
                     published=True, level="beginner", order=0, goals=(), days_per_week=3):
        """
        ``weeks``: ``[[routine, …], …]`` → Week 1.., Day 1.. in that order.
        ``sports`` defaults to Football.
        """
        program = TrainingProgram(
            slug=slug, name=name or slug.replace("-", " ").title(), summary="A plan",
            description="First paragraph.\n\nSecond.", level=level, access=access,
            is_published=published, order=order, days_per_week=days_per_week,
        )
        program.save()
        program.sports.set([self.football] if sports is None else sports)
        if goals:
            program.goals.set(goals)
        for number, routines in enumerate(weeks, start=1):
            week = ProgramWeek(program=program, number=number, title=f"Week {number} title",
                               notes=f"Week {number} notes")
            week.save()
            for order_, routine in enumerate(routines, start=1):
                ProgramDay(week=week, order=order_, routine=routine,
                           notes=f"Tip {number}.{order_}").save()
        return program

    def days_of(self, program):
        return list(
            ProgramDay.objects.filter(week__program=program)
            .select_related("week", "routine").order_by("week__number", "order")
        )

    def enrollment(self, user=None, **filters):
        return ProgramEnrollment.objects.filter(user=user or self.player, **filters).first()

    def completions(self, enrollment):
        return list(
            ProgramDayCompletion.objects.filter(enrollment=enrollment)
            .order_by("day__week__number", "day__order")
            .values_list("day__week__number", "day__order", "kind")
        )

    def basic_drill_sets(self):
        """A session body's exercises for the Basics routine."""
        return [(self.toe_taps, [{"seconds": 30, "count": 40}]), (self.squats, [{"reps": 12}])]

    def start(self, program, **body):
        return self.client.post(program_url(program, "/start"), body, format="json")

    def log_day(self, day, **kwargs):
        return self.log(self.basic_drill_sets(), program_day_id=str(day.id), **kwargs)
