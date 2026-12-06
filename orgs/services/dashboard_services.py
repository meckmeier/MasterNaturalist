from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection
from django.utils import timezone
from django.contrib.auth import get_user_model

import django
import platform

from datetime import timedelta
from django.contrib.auth import get_user_model

from orgs.context_processors import state
from orgs.models import (
    Organization,
    OrganizationEnrollmentRequest,
    Location,
    Activity,
    Session,
    Profile,
    ActivityUpload,
    Pending_Activity,
    Pending_Location,
    Pending_Session,
    EmailLog,
    ActivityLog,
    State,
)
from orgs.utils import get_postmark_period_start

def get_database_summary(state):

   return {
    "title": "Objects Created",
    "icon": "database",
    "rows": [
        ("Organizations", OrganizationEnrollmentRequest.objects.filter(created_org__isnull=False,state=state).count()),
        ("Locations", Location.objects.filter(org__organizationenrollmentrequest__created_org__isnull=False, org__home_state=state).count()),
        ("Activities", Activity.objects.filter( org__organizationenrollmentrequest__created_org__isnull=False, org__home_state=state).count()),
        ("Sessions", Session.objects.filter(activity__org__organizationenrollmentrequest__created_org__isnull=False, activity__org__home_state=state).count()),
    ],
}

    
def get_data_quality_summary(state):

    return {
        "title": "Data Quality",
            "icon": "data_quality",
            "rows": [
                ("organizations_without_activities", Organization.objects.visible_in(state).filter( activities__isnull=True).distinct().count()),
                ("orgs without managers", Organization.objects.visible_in(state).filter(managed__isnull=True).distinct().count()),
                ("uploaded_activities", Activity.objects.for_state(state).filter( source_upload__isnull=False).count()),
                ("clicked_activities", Activity.objects.for_state(state).filter(interest_count__gt=0).count()),
                ("activity log", ActivityLog.objects.filter(state=state).count()),
            ]

    }

def get_freshness_summary():

    return { "title": "Freshness",
                "icon": "freshness",
                "rows": [
                    ("newest_organization", Organization.objects.order_by( "-created_at" ).first()),
                    ("newest_activity", Activity.objects.order_by( "-created_at" ).first()),
                    ("newest_location", Location.objects.order_by("-created_at").first()),
                    ("latest_upload", ActivityUpload.objects.order_by("-uploaded_at").first()),
                    ("latest_user",Profile.objects.order_by("-terms_accepted_at").first()),

                ]

    }
def get_security_summary(state):
    
    User = get_user_model() 
    return { "title": "Security",
               "icon": "security",
               "rows": [

                    ("system users", Profile.objects.count()),
                    (f"{state} managers",Profile.objects.filter(
                            managers__org__in=Organization.objects.active().visible_in(state).values("pk")
                        ).distinct().count()),
                    ("staff", User.objects.filter(is_staff=True).count()),
                    ("inactive", User.objects.filter(is_active=False).count()),
            ]
       
    }

def get_email_summary():


    # Use the same billing period as safe_send_mail()
    period_start = get_postmark_period_start()

    monthly_limit = settings.EMAIL_MONTHLY_LIMIT
    hourly_limit = settings.EMAIL_HOURLY_LIMIT

    # Successful emails during current billing cycle
    monthly_sent = EmailLog.objects.filter(
        sent_at__gte=period_start,
        status="SENT",
    ).count()

    # Successful emails during the last hour
    hourly_sent = EmailLog.objects.filter(
        sent_at__gte=timezone.now() - timedelta(hours=1),
        status="SENT",
    ).count()

    remaining = max(0, monthly_limit - monthly_sent)

    actual_percent = (
        monthly_sent / monthly_limit * 100
        if monthly_limit > 0 else 0
    )

    # Dashboard status
    email_enabled = (
        os.getenv("EMAIL_ENABLED", "True").lower() == "true"
    )

    if not email_enabled:
        health = "disabled"
    elif actual_percent >= 95:
        health = "danger"
    elif actual_percent >= 80:
        health = "warning"
    else:
        health = "success"

    return {
        "monthly_sent": monthly_sent,
        "monthly_limit": monthly_limit,
        "monthly_remaining": remaining,
        "monthly_percent": min(100, round(actual_percent, 1)),
        "monthly_percent_label": round(actual_percent, 1),

        "hourly_sent": hourly_sent,
        "hourly_limit": hourly_limit,

        "period_start": period_start,
        "enabled": email_enabled,
        "health": health,
    }

def get_performance_summary():

    with connection.cursor() as cursor:

        cursor.execute("SELECT version();")

        db_version = cursor.fetchone()[0]

    return { "title": "Email",
               "icon": "email",
               "rows": [

       ( "database_engine", connection.vendor),
       ("database_version", db_version),
       ("database_name", connection.settings_dict["NAME"]),

               ]

        

    }

def get_development_summary():

    return { "title": "Email",
               "icon": "email",
               "rows": [

       ( "django",

            django.get_version()),

       ( "python",

            platform.python_version()),

        ("debug",

            settings.DEBUG),

        ("timezone",

            settings.TIME_ZONE),

       ( "allowed_hosts",

            settings.ALLOWED_HOSTS),
               ]
    }
def get_pending_enrollments(state):

    return OrganizationEnrollmentRequest.objects.filter(
        status="p",
        state=state
    ).count()

def build_dashboard(state):
    return {
        "sections": [
            get_database_summary(state),
            get_data_quality_summary(state),
            get_freshness_summary(),
            get_security_summary(state),
            get_email_summary(),
            get_performance_summary(),
            get_development_summary(),
        ],
          "pending_enrollments": get_pending_enrollments(state),
    }


def build_system_dashboard():



    User = get_user_model()
    now = timezone.now()
    thirty_days_ago = now - timedelta(days=30)

    # --------------------------------------------------
    # Database health
    # --------------------------------------------------
    database = {
        "healthy": False,
        "engine": connection.vendor,
        "name": connection.settings_dict["NAME"],
        "version": "Unavailable",
    }

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT version();")
            database["version"] = cursor.fetchone()[0]
        database["healthy"] = True
    except Exception as exc:
        database["error"] = str(exc)

     # --------------------------------------------------
    # Content totals by state
    # --------------------------------------------------
    content_by_state = []

    for state in State.objects.all().order_by("abbr"):
        organizations = Organization.objects.filter(
            home_state=state
        ).count()

        locations = Location.objects.filter(
            org__home_state=state
        ).count()

        activities = Activity.objects.filter(
            org__home_state=state
        ).count()

        sessions = Session.objects.filter(
            activity__org__home_state=state
        ).count()

        if organizations or locations or activities or sessions:
            content_by_state.append({
                "state": state.abbr,
                "organizations": organizations,
                "locations": locations,
                "activities": activities,
                "sessions": sessions,
            })

    content_totals = {
        "organizations": sum(row["organizations"] for row in content_by_state),
        "locations": sum(row["locations"] for row in content_by_state),
        "activities": sum(row["activities"] for row in content_by_state),
        "sessions": sum(row["sessions"] for row in content_by_state),
    }

    # --------------------------------------------------
    # Users and security
    # --------------------------------------------------
    users = {
        "total": User.objects.count(),
        "active": User.objects.filter(is_active=True).count(),
        "inactive": User.objects.filter(is_active=False).count(),
        "staff": User.objects.filter(is_staff=True).count(),
        "superusers": User.objects.filter(is_superuser=True).count(),
        "profiles": Profile.objects.count(),
    }

    # --------------------------------------------------
    # Email delivery
    # --------------------------------------------------
    email = {
        "sent": EmailLog.objects.filter(status="SENT").count(),
        "failed": EmailLog.objects.filter(status="FAILED").count(),
        "blocked_hourly": EmailLog.objects.filter(
            status="BLOCKED_HOURLY"
        ).count(),
        "blocked_monthly": EmailLog.objects.filter(
            status="BLOCKED_MONTHLY"
        ).count(),
        "disabled": EmailLog.objects.filter(status="DISABLED").count(),
    }

    # --------------------------------------------------
    # Usage over the last 30 days
    # --------------------------------------------------
    recent_logs = ActivityLog.objects.filter(
        created_at__gte=thirty_days_ago
    )

    usage = {
        "total_events": recent_logs.count(),
        "unique_sessions": recent_logs.exclude(
            session_key__isnull=True
        ).exclude(
            session_key=""
        ).values("session_key").distinct().count(),

        "calendar_views": recent_logs.filter(
            action="calendar_view"
        ).count(),

        "map_views": recent_logs.filter(
            action="map_view"
        ).count(),

        "organization_views": recent_logs.filter(
            action="org_list_view"
        ).count(),

        "activity_views": recent_logs.filter(
            action="activity_list_view"
        ).count(),

        "interest_clicks": recent_logs.filter(
            action="interest_click"
        ).count(),

        "favorites_added": recent_logs.filter(
            action="favorite_add"
        ).count(),

        "favorites_removed": recent_logs.filter(
            action="favorite_remove"
        ).count(),
    }

    # --------------------------------------------------
    # Recent administrative/content activity
    # --------------------------------------------------
    administrative_actions = [
        "org_enroll",
        "profile_update",
        "org_update",
        "activity_create",
        "activity_update",
        "location_create",
        "location_update",
        "upload_success",
        "upload_cancel",
        "upload_rollback",
        "feedback",
    ]

    recent_admin_activity = (
        ActivityLog.objects
        .filter(action__in=administrative_actions)
        .select_related("user", "state", "org")
        .order_by("-created_at")[:10]
    )

    # --------------------------------------------------
    # Data freshness
    # --------------------------------------------------
    freshness = {
        "organization": Organization.objects.order_by(
            "-created_at"
        ).first(),

        "activity": Activity.objects.order_by(
            "-created_at"
        ).first(),

        "location": Location.objects.order_by(
            "-created_at"
        ).first(),

        "upload": ActivityUpload.objects.order_by(
            "-uploaded_at"
        ).first(),
    }

    # --------------------------------------------------
    # Application environment
    # --------------------------------------------------
    application = {
        "django_version": django.get_version(),
        "python_version": platform.python_version(),
        "debug": settings.DEBUG,
        "timezone": settings.TIME_ZONE,
    }

    return {
        "database": database,
        "content_by_state": content_by_state,
        "content_totals": content_totals,
        "users": users,
        "email": email,
        "usage": usage,
        "recent_admin_activity": recent_admin_activity,
        "freshness": freshness,
        "application": application,
    }
