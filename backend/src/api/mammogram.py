import logging
import os
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from sqlalchemy import text
from ..db.session import get_db, get_questionnaire_db
from ..core.cache import cached
from ..core.config import settings
from ..mammogram_service import get_portal_mammogram_dashboard
from ..services.retrospective_storage import count_source_bucket_cases

router = APIRouter()
logger = logging.getLogger(__name__)

# The bucket count is cached on its own, much shorter than the dashboard, so
# newly uploaded folders show up quickly. Failures are not cached (cached()
# doesn't store exceptions), so a transient error retries on the next request.
RETRO_COUNT_CACHE_TTL_SECONDS = int(os.getenv("RETRO_COUNT_CACHE_TTL_SECONDS", "30"))


def _get_retrospective_case_count() -> int:
    if not settings.RETROSPECTIVE_SOURCE_BUCKET:
        return 0
    try:
        return cached(
            "retrospective-source-count",
            lambda: int(
                count_source_bucket_cases(settings.RETROSPECTIVE_SOURCE_BUCKET).get("total_case_count") or 0
            ),
            ttl=RETRO_COUNT_CACHE_TTL_SECONDS,
        )
    except Exception as e:
        logger.warning(f"Could not compute retrospective case count: {e}")
        return 0

@router.get("/portal-stats")
def get_mammogram_portal_stats(
    app_db: Session = Depends(get_db),
    questionnaire_db: Session = Depends(get_questionnaire_db),
):
    try:
        # Dashboard is cached for the long TTL without the bucket count;
        # the count is overlaid fresh (short TTL) on a copy of the result.
        base = cached("portal-stats", lambda: get_portal_mammogram_dashboard(
            app_db, questionnaire_db,
        ))
        return {**base, "retrospectiveCaseCount": _get_retrospective_case_count()}
    except Exception as e:
        logger.error(f"Error computing portal mammogram stats: {e}")
        retrospective_case_count = _get_retrospective_case_count()
        return {
            "totalAssessments": 0,
            "totals": {"imaging_studies": 0, "reports": 0, "total": 0},
            "viewTypeCounts": [],
            "setCompleteness": [],
            "reportCompleteness": [],
            "completionRate": {"viewsUploaded": 0, "totalSubjects": 0, "rate": 0.0},
            "byHospital": [],
            "hospitalTypeBreakdown": [],
            "reportsByHospital": [],
            "biradsByInstituteAndSide": [],
            "assessmentInstitutesCount": 0,
            "assessmentStatesCount": 0,
            "retrospectiveCaseCount": retrospective_case_count,
            "error": str(e),
        }