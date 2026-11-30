# recruitments/distances.py
"""
The distances a player can pick, in one leaf module.

Kept apart from ``services/discover_service.py`` (which re-exports
``DEFAULT_MAX_DISTANCE_KM`` under its old name) because ``models.py`` needs
the default for ``TrialAlertSettings.radius_km``, and the models cannot import
a service: the service imports the selectors, which import the models.
"""

# "Near you" on Discover, and the trial-alert radius when a player never chose
# one. One number, so a trial that is "near you" on Discover is one the
# alerts would also have told you about.
DEFAULT_MAX_DISTANCE_KM = 50

# The trial-alert radius choices, in km. The largest is also the size of the
# box TrialMatchService prefilters candidates with.
TRIAL_ALERT_RADIUS_CHOICES = (10, 25, 50, 100)
MAX_TRIAL_ALERT_RADIUS_KM = max(TRIAL_ALERT_RADIUS_CHOICES)
