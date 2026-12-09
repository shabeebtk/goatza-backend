from django.urls import path

from apps.training.views.training_views import (
    BestsAPIView,
    CalendarAPIView,
    CatalogAPIView,
    ExerciseDeleteAPIView,
    ExerciseDetailAPIView,
    ExerciseHistoryAPIView,
    ExerciseProgressAPIView,
    ExercisesAPIView,
    HomeAPIView,
    PrefillAPIView,
    ProgramDetailAPIView,
    ProgramLeaveAPIView,
    ProgramSkipDayAPIView,
    ProgramStartAPIView,
    ProgramsAPIView,
    ProgressAPIView,
    RoutineCopyAPIView,
    RoutineDeleteAPIView,
    RoutineDetailAPIView,
    RoutinesAPIView,
    SessionCardAPIView,
    SessionDeleteAPIView,
    SessionDetailAPIView,
    SessionsAPIView,
    SettingsAPIView,
    TrainingSummaryAPIView,
)

# base endpoint - training/
#
# NO TRAILING SLASHES (see careers/urls.py). Literal paths first; the id
# routes take a <uuid:…>, so a word can never be read as an id.
urlpatterns = [
    path('catalog', CatalogAPIView.as_view()),
    path('home', HomeAPIView.as_view()),
    path('settings', SettingsAPIView.as_view()),
    path('prefill', PrefillAPIView.as_view()),
    path('progress', ProgressAPIView.as_view()),

    path('exercises', ExercisesAPIView.as_view()),
    path('exercises/<uuid:exercise_id>', ExerciseDetailAPIView.as_view()),
    path('exercises/<uuid:exercise_id>/delete', ExerciseDeleteAPIView.as_view()),
    path('exercises/<uuid:exercise_id>/history', ExerciseHistoryAPIView.as_view()),
    path('exercises/<uuid:exercise_id>/progress', ExerciseProgressAPIView.as_view()),

    path('routines', RoutinesAPIView.as_view()),
    path('routines/<uuid:routine_id>', RoutineDetailAPIView.as_view()),
    path('routines/<uuid:routine_id>/delete', RoutineDeleteAPIView.as_view()),
    path('routines/<uuid:routine_id>/copy', RoutineCopyAPIView.as_view()),

    path('programs', ProgramsAPIView.as_view()),
    path('programs/<uuid:program_id>', ProgramDetailAPIView.as_view()),
    path('programs/<uuid:program_id>/start', ProgramStartAPIView.as_view()),
    path('programs/<uuid:program_id>/skip-day', ProgramSkipDayAPIView.as_view()),
    path('programs/<uuid:program_id>/leave', ProgramLeaveAPIView.as_view()),

    path('sessions', SessionsAPIView.as_view()),
    path('sessions/<uuid:session_id>', SessionDetailAPIView.as_view()),
    path('sessions/<uuid:session_id>/delete', SessionDeleteAPIView.as_view()),
    path('sessions/<uuid:session_id>/card', SessionCardAPIView.as_view()),
    path('calendar', CalendarAPIView.as_view()),
    path('bests', BestsAPIView.as_view()),
    path('summary/<str:username>', TrainingSummaryAPIView.as_view()),
]
