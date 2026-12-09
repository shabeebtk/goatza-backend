"""
URL configuration for core project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include

from core.views.health_views import healthz
from apps.admin_mcp.views import oauth as admin_mcp_oauth
from apps.boosts.views.boost_views import BoostsAPIView
from apps.profileviews.views.profile_view_views import ProfileViewListAPIView

urlpatterns = [
    path('admin/', admin.site.urls),

    # Infra liveness probe, and the ONE anonymous route that is not in
    # core/public_urls.py — it is a plain Django view precisely so it bypasses
    # JWT auth, the terms gate and every throttle (see its module docstring).
    # Render polls it constantly; set Health Check Path = /healthz there.
    #
    # No trailing slash: Render's probe requests exactly what is configured and
    # a 301 from APPEND_SLASH would be a redirect it has to follow on every
    # poll.
    path('healthz', healthz),

    # The admin connector's OAuth (apps/admin_mcp). Plain Django views, no JWT:
    # Claude or ChatGPT discover the server, register, send the person to the
    # consent page on their Django-admin session, and swap the code for
    # tokens. Every one answers 404 while ADMIN_MCP_ENABLED is off. /mcp itself
    # never reaches Django: core/asgi.py hands it to the MCP app.
    path('.well-known/oauth-protected-resource',
         admin_mcp_oauth.protected_resource_metadata),
    path('.well-known/oauth-protected-resource/mcp',
         admin_mcp_oauth.protected_resource_metadata),
    path('.well-known/oauth-authorization-server',
         admin_mcp_oauth.authorization_server_metadata),
    path('oauth/', include('apps.admin_mcp.oauth_urls')),
    # Its media inbox (JWT, staff with the connector permission; 404 for
    # anyone else) and the export_csv download (a signed link, no login).
    path('admin-mcp/', include('apps.admin_mcp.urls')),

    # The one anonymous-reachable prefix — see core/public_urls.py. Everything
    # outside it stays behind IsAuthenticated.
    path('public/', include('core.public_urls')),

    # ABOVE 'user/': accounts.urls owns '<str:username>/details', so a later
    # include would let a user called "cv" shadow the CV settings endpoint.
    path('user/cv/', include('apps.cv.urls')),

    path('user/', include('apps.accounts.urls')),
    path('sports/', include('apps.sports.urls')),
    path('connections/', include('apps.connections.urls')),
    path('posts/', include('apps.posts.urls')),
    path('feed/', include('apps.feed.urls')),
    path('notifications/', include('apps.notifications.urls')),
    path('conversations/', include('apps.messaging.urls')),
    path('organizations/', include('apps.organization.urls')),
    path('recruitments/', include('apps.recruitments.urls')),
    path('highlights/', include('apps.highlights.urls')),
    path('careers/', include('apps.careers.urls')),
    path('achievements/', include('apps.achievements.urls')),

    # An organization's standing groups of players. Its own top-level prefix,
    # like matches: nothing under 'user/' or 'organizations/' can shadow it.
    path('squads/', include('apps.squads.urls')),

    # An organization's page: the club's editor and the signed-in showcase.
    # The anonymous read is /public/organization/<username>/page.
    path('page/', include('apps.orgpages.urls')),

    # The org page's enquiry form and the org's inbox. The form is AllowAny
    # but NOT under 'public/': that prefix is an allow-list of anonymous
    # READS, and this is a write with its own per-IP throttle.
    path('enquiries/', include('apps.enquiries.urls')),

    # A coach's or scout's private watchlists (X-Actor: user). No trailing
    # slashes, like every newer app.
    path('scouting/', include('apps.scouting.urls')),

    # Training (X-Actor: user, a player acting as themselves) and the shared
    # activity streak it feeds with the Match diary. No trailing slashes.
    path('training/', include('apps.training.urls')),
    path('streaks/', include('apps.streaks.urls')),
    # A player's badges (X-Actor: user), and the profile read any signed-in
    # actor may make. No trailing slashes.
    path('badges/', include('apps.badges.urls')),

    # What the current actor's plan includes. Reads only; the pricing page's
    # anonymous read is /public/billing/plans.
    path('billing/', include('apps.billing.urls')),

    # Who viewed your profile, private browsing, and the record call every
    # signed-in profile open makes. The list is ALSO served without the
    # trailing slash: `/profile-views?days=` would otherwise be a 301 to
    # `/profile-views/`, and a redirect answer to a CORS preflight fails the
    # request outright.
    # Boosts (apps/boosts): the bare /boosts is the list and the start, for
    # the same reason as /profile-views below.
    path('boosts', BoostsAPIView.as_view()),
    path('boosts/', include('apps.boosts.urls')),
    path('profile-views', ProfileViewListAPIView.as_view()),
    path('profile-views/', include('apps.profileviews.urls')),

    # No username-shadowing hazard here, unlike cv: the diary hangs off its own
    # top-level prefix rather than under 'user/', so ordering does not matter.
    path('matches/', include('apps.matches.urls')),

    path('moderation/', include('apps.moderation.urls')),

    # Server-side conversion of originals the browser could not convert —
    # capabilities, and the jobs a `source` upload is handed to.
    path('media/', include('apps.media.urls')),

    # "Report a problem" — the app is broken, not somebody's behaviour. Abuse
    # reporting is 'moderation/' above; the two share nothing but the word.
    # The logged-out half of this is in core/public_urls.py.
    path('support/', include('apps.support.urls')),

    # Install/open telemetry from the installed web app. AllowAny (it must work
    # before sign-in), but not under 'public/' for the same reason places and
    # legal are not: that prefix is an allow-list of anonymous reads of OUR
    # data, and this is a write that reads nothing.
    path('app/', include('apps.pwa.urls')),

    # Terms/privacy versions and the consent write. 'versions' is AllowAny but
    # not under 'public/' for the same reason places is not: that prefix is an
    # allow-list of anonymous reads of OUR data, and this returns four
    # published constants. The signup form needs it before an account exists.
    path('legal/', include('apps.legal.urls')),

    # The child's side of parental consent. Authenticated but deliberately
    # OUTSIDE the terms gate (see guardians/views/consent_views.py): these are
    # the endpoints a locked minor uses to get unlocked, so they must work when
    # the rest of the account does not.
    path('guardian/', include('apps.guardians.urls')),

    # Google Places proxy. AllowAny, but deliberately NOT under 'public/':
    # core.public_urls is an allow-list of anonymous reads of OUR data, and
    # these two endpoints read none of it — they spend money at Google. The
    # guard that matters is places.throttles plus the daily cap, not a
    # permission class. The public /join city picker is why they are open.
    path('places/', include('apps.places.urls')),
]
