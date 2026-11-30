import logging

from core.views.base_views import BaseAPIView
from core.decorators.actor_required import org_required
from apps.billing import entitlements
from apps.billing.catalog import FeatureKey
from apps.organization.selectors.dashboard_selectors import DashboardSelector
from utils.response import response_data


logger = logging.getLogger(__name__)


class OrganizationDashboardAPIView(BaseAPIView):
    """
    GET /organizations/dashboard?range=30

    Aggregated overview for the acting organization's admin dashboard. The actor
    must be an organization (membership already verified by resolve_actor);
    @org_required blocks user actors. `range` is one of 7 / 30 / 90 days and
    bounds the in-range stats, the daily trend series and the top-posts window.

    The org's plan decides how far back it may look (org.analytics_days): a
    longer range is answered with the longest one it has, never refused, and
    `range_limit` says what that is and which plan has more.
    """

    @staticmethod
    def _longest_range(account):
        """The longest range this account may read; the shortest if none fits."""
        ranges = sorted(DashboardSelector.ALLOWED_RANGES)
        limit = entitlements.effective_limit(account, FeatureKey.ORG_ANALYTICS_DAYS)
        allowed = [days for days in ranges if limit is None or days <= limit]
        return allowed[-1] if allowed else ranges[0]

    @org_required
    def get(self, request):
        TAG = "OrganizationDashboardAPIView"
        try:
            organization = request.actor.organization

            # Lenient range parsing — junk/unknown values fall back to default
            # rather than erroring the whole dashboard.
            try:
                range_days = int(request.query_params.get("range", DashboardSelector.DEFAULT_RANGE))
            except (ValueError, TypeError):
                range_days = DashboardSelector.DEFAULT_RANGE
            if range_days not in DashboardSelector.ALLOWED_RANGES:
                range_days = DashboardSelector.DEFAULT_RANGE

            account = entitlements.account_for_org(organization)
            max_days = self._longest_range(account)
            range_days = min(range_days, max_days)

            data = DashboardSelector.get_dashboard(organization, range_days)
            data["range_limit"] = {
                "max_days": max_days,
                "upgrade": entitlements.upgrade_for(
                    account, FeatureKey.ORG_ANALYTICS_DAYS
                ),
            }

            logger.info(f"{TAG} | org={organization.id} | range={range_days}")

            return response_data(success=True, data=data)
        except Exception as e:
            logger.error(f"{TAG} | Error | {str(e)}")
            return response_data(
                success=False,
                message="Something went wrong",
                status_code=500,
                error=str(e),
            )
