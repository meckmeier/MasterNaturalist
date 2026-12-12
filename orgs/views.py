from warnings import filters

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.admin.views.decorators import staff_member_required
from django.core.exceptions import PermissionDenied

from django.core.management import call_command
from django.core.paginator import Paginator
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError
from django.db import transaction
from django.db.models import Q, Min, Prefetch, F, Sum, Count, Max, Avg
from django.db.models.functions import TruncDate
from django.http import  Http404, HttpResponseNotFound, HttpResponseRedirect,  HttpResponse, HttpResponseForbidden, JsonResponse, request
from django.shortcuts import render, redirect, get_object_or_404
from django.views.decorators.http import require_POST
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.db.models import Count, Q
from urllib.parse import urlencode

from datetime import date, time, timedelta, datetime
from pathlib import Path
from .utils import  safe_send_mail
import markdown
import json


from collections import defaultdict
from collections import OrderedDict
from io import StringIO
from orgs.models import *
from .forms import *
from .utils import build_activity_cards

from orgs.services.csv_importer import CSVImporter
from orgs.services.helper_function import get_county_from_zip, normalize_address_key, similarity, normalize_location_name
from orgs.services.activity_tracker import track_activity
from orgs.services.dashboard_services import build_dashboard, build_system_dashboard
from orgs.services.mapping import build_mapping, build_dropdown_options, validate_mapping, build_default_mapping
from orgs.services.pending import build_pending_for_upload
from orgs.services.publish import publish_pending_upload

from .decorators import org_access_required, state_required, superuser_required



@login_required
@staff_member_required
def run_cleanup_old_imports(request):
    output = None

    if request.method == "POST":
        out = StringIO()

        call_command(
            "cleanup_old_imports",
            days=20,
            delete=True,
            stdout=out,
        )

        output = out.getvalue()

    return render(request, "orgs/staff/run_cleanup_imports.html", {
        "output": output,
    })



@login_required
def run_update_latlng(request):
    state = request.state
    is_state_admin = (
            request.user.is_authenticated
            and request.user.profile.state_admin_roles.filter(state=state).exists()
        )
    
    if not (
            request.user.is_superuser
            or request.user.is_staff
            or is_state_admin
        ):
            raise PermissionDenied
    output = None

    if request.method == "POST":
        out = StringIO()

        call_command(
            "update_latlng",
            stdout=out,
            limit=10,
        )

        output = out.getvalue()

    return render(request, "orgs/staff/run_update_latlng.html", {
        "output": output,
    })


@login_required
def org_enrollment_list(request):
    from django.db.models import Case, When, Value, IntegerField
    state = request.state
    is_state_admin = (
            request.user.is_authenticated
            and request.user.profile.state_admin_roles.filter(state=state).exists()
        )
    
    if not (
            request.user.is_superuser
            or request.user.is_staff
            or is_state_admin
        ):
            raise PermissionDenied
    
    enrollments = OrganizationEnrollmentRequest.objects.filter(state=state).annotate(
        pending_first=Case(
            When(status="p", then=Value(0)),
            default=Value(1),
            output_field=IntegerField(),
        )
    ).order_by("pending_first", "-created_at")

    return render(request, "orgs/staff/org_enrollment_list.html", {"enrollments": enrollments})

def help(request):
    return render(request, "orgs/help.html")

def help_video(request, video_id):
    # This view renders a help video page based on the provided video_id.
    # You can customize the template to display the video and any additional information.
    return render(request, "orgs/help_video.html", {"video_id": video_id})



@login_required
@state_required
def org_deny(request, enrollment_id):
    state = request.state

    is_state_admin = (
                request.user.is_authenticated
                and request.user.profile.state_admin_roles.filter(state=state).exists()
            )
        
    if not (
                request.user.is_superuser
                or request.user.is_staff
                or is_state_admin
            ):
            raise PermissionDenied

        
    enrollment = get_object_or_404(
        OrganizationEnrollmentRequest,
        id=enrollment_id,
        state=request.state
    )

    if request.method == "POST":
        enrollment.status = "d"
        enrollment.reviewed_at = timezone.now()
        enrollment.reviewed_by = request.user
        
        enrollment.save()
        email = enrollment.contact_email.lower().strip()
        
        safe_send_mail(subject="Your request to add an organization on Wild Paths {enrollment.state} has been DENIED",
                   message=f"""
                        Hello,

                        Your organization, {enrollment.org_name}, has been denied for Wild Paths.

                        If you believe this request was denied unjustly, you may respond to this email with an explanation.


                        Thank you!
                        """,
                         category="org_enrollment",
                                from_email=settings.DEFAULT_FROM_EMAIL,
                                recipient_list=[email],
                                fail_silently=False,
                            )
                                
        messages.success(request, "Organization request denied.")

    return redirect("org_enrollment_list")


@state_required
@transaction.atomic
def org_approve(request, enrollment_id):
    state = request.state
    is_state_admin = (
                request.user.is_authenticated
                and request.user.profile.state_admin_roles.filter(state=state).exists()
            )
        
    if not (
                request.user.is_superuser
                or request.user.is_staff
                or is_state_admin
            ):
                raise PermissionDenied
        
    enrollment = get_object_or_404(OrganizationEnrollmentRequest, id=enrollment_id, state=request.state)
    if request.method != "POST":
        return render(request, "orgs/org_approve.html", {"enrollment": enrollment})
    if enrollment.status=="a":
        messages.info(request, "This enrollment has already been approved.")
        return redirect("org_enrollment_list")
    if enrollment.status=="d":
        messages.info(request, "This enrollment has already been denied.")
        return redirect("org_enrollment_list")
    
    
    # Create the organization (it will be logged as created by the staff member approving it.)
    org = Organization.objects.create(
            org_name=enrollment.org_name,
            about=enrollment.about,
            org_url=enrollment.org_url,
            volunteer_url=enrollment.volunteer_url,
            training_url=enrollment.training_url,
            news_source=enrollment.news_source,
            news_url=enrollment.news_url,
            region=enrollment.region,
            home_state=enrollment.state , 
            is_national=False,
            created_by=request.user.profile,
            updated_by=request.user.profile,
        )
    enrollment.created_org = org
    enrollment.save()
    
    path = reverse("org_mgmt")
    org_url = f"{settings.SITE_URL}{path}?org={org.id}"

    if enrollment.address and enrollment.zip:
        # Create a default location for the organization
        loc=Location.objects.create(
            org=org,
            loc_name=enrollment.location_name or org.org_name,
            address=enrollment.address,
            zip_code=enrollment.zip,
            county_id=get_county_from_zip(enrollment.zip, enrollment.state),
            us_state=enrollment.state,
            city_name=enrollment.city,
        )
        loc.save()
        org.default_location = loc
        org.save()
    # Optionally, you could also create an OrgManager entry for the contact person here if you want them to have immediate access.
    email = enrollment.contact_email.lower().strip()
    user=User.objects.filter(email__iexact=email).first()
    if user and hasattr(user, "profile"):
        OrgManager.objects.get_or_create(profile=user.profile, org=org, role="owner")

        safe_send_mail(subject=f"Organization Approved on Wild Paths {org.home_state} - You Can Now Manage It",
                   message=f"""
                        Hello,

                        Your organization, {org.org_name}, has been approved for Wild Paths {org.home_state}.

                        To manage this organization, you will need to login. From there you should see the new Manage Organization button.

                        For more details on how to manage your organization, you can view this tutorial: https://wildpaths.org/help/video/9Vdfv2czSvE/

                        If you are currently logged in, you can use this link to see the new organization. {org_url}

                        Thank you!
                        """,
                        category="org_enrollment",
                                from_email=settings.DEFAULT_FROM_EMAIL,
                                recipient_list=[email],
                                fail_silently=False,
                            )
    else:
        invite = OrgInvite.objects.create(
            org=org,
            email=email,
            role="owner",
            created_by=request.user.profile,
        )

        invite_url = request.build_absolute_uri(reverse("accept_org_invite", args=[invite.token]))
        safe_send_mail(subject=f"Organization Approved on Wild Paths {org.home_state} - Create Your Account",
                   message=f"""
                        Hello,

                        Your organization, {org.org_name}, has been approved for Wild Paths {org.home_state}.

                        Please use this link to create your login and manage the organization:

                        {invite_url}

                        Note: you will be asked to reconfirm your email during this process. Once you have
                        successfully create your username and are able to login, you may use this link to see the 
                        newly created organization management page: {org_url}
                        Thank you!
                        """,
                        category="org enrollment",
                                from_email=settings.DEFAULT_FROM_EMAIL,
                                recipient_list=[email],
                                fail_silently=False,
                            )
                                
    # Mark the enrollment as approved
    enrollment.status = "a"
    enrollment.approved_by = request.user.profile
    enrollment.approved_at = timezone.now()

    enrollment.save()

    messages.success(request, f"Organization '{org.org_name}' has been approved and created.")
    return redirect("org_enrollment_list")

@login_required
@state_required
def org_mgr_reminder(request, enrollment_id):
    state=request.state
    is_state_admin = (
                request.user.is_authenticated
                and request.user.profile.state_admin_roles.filter(state=state).exists()
            )
        
    if not (
                request.user.is_superuser
                or request.user.is_staff
                or is_state_admin
            ):
                raise PermissionDenied
        
    enrollment = get_object_or_404(OrganizationEnrollmentRequest, id=enrollment_id, state=request.state)
    
    email = enrollment.contact_email.lower().strip()
    org_name = enrollment.org_name
    your_name = enrollment.contact_name


    safe_send_mail(
            subject=f"Organization Management on Wild Paths {enrollment.state}",
            message=f"""
Hello {your_name},

Thank you for creating {org_name} at WildPaths.org! I noticed that your organization still doesn't have a manager though. Generally, after I approve your organization, you should receive an email from me (mary@eckmeier.com) with a link to create your username which will become the manager. Sometimes it can get stuck in Spam folders, so you may have missed it. If you would like to add in activities or locations for your organization, you will need to create a username.

If you cannot find the email from me, you can just use the REGISTER link on the main page to create a username. Be sure to use this email ({email})- and let me know when you have created it and I will assign you to manage the organization.

If you have other questions, please reach out. If you would like more details on how to manage an organization, there is a document, as well as a video under Tutorials and Documentation.

Thanks again for joining us!
Mary
WildPaths.org
            """,
            category="org_enrollment",
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[email],
            fail_silently=False,
        )

    messages.success(request, f"Reminder email sent to {email}.")
    
    return redirect("staff_orgs_nomgr")

def landing(request):
     # view only shows the main landing page. all info is rendered in the html page.
    if request.state is None:
        states = State.objects.filter(is_active=True)
        last = request.COOKIES.get("last_state")
        if last and not request.GET.get("change"):
            match = states.filter(slug=last).first()
            if match:
                return redirect(f"/{match.slug}/")
        return render(request, "orgs/state_picker.html", {"states": states})
    
    return render(
        request,
        "orgs/landing.html")

@state_required
def orgs(request):
    #introducing the state filter
    state= request.state
    filter_params = [
        "q",
        "org",
        "org_id",
        "my_orgs",
        "county",
        "region",
        "has_volunteer",
        "has_training",
        "is_national",
    ]

    has_filters = any(request.GET.get(param) for param in filter_params)

    if not has_filters:
        track_activity(request, action="org_list_view")

    # view that runs the org list - this page has it's own filter page.
    q = request.GET.get("q", "")
    locations_qs = Location.objects.active()
    active_filters = []


    activities_qs = (
        Activity.objects.active()
        .prefetch_related(
            Prefetch(
                "sessions",
                queryset=Session.objects.current().order_by("start"),
            )
        )
    )

    org_queryset = (
        Organization.objects.active().visible_in(state)
        .order_by("org_name")
        .prefetch_related(
            Prefetch(
                "activities",
                queryset=activities_qs,
                to_attr="pre_activities",
            ),
            Prefetch(
                "locations",
                queryset=locations_qs,
                to_attr="pre_locs",
            ),
        )
    )
 
    get_data = request.GET.copy()
    
    
    if "org_id" in get_data and "org" not in get_data:
        get_data["org"]=get_data["org_id"]
    
    filter_form=OrgFilterForm(get_data or None, state=state)
    if filter_form.is_valid():
        
        data = filter_form.cleaned_data
        has_volunteer = data.get("has_volunteer")
        has_training = data.get("has_training")
        is_national = data.get("is_national")
        if data.get("org"):
            org_queryset=org_queryset.filter(id=data["org"].id)

        if data.get("my_orgs"):
            followed_orgs = request.user.profile.following_orgs.active()
            org_queryset = org_queryset.filter(pk__in=followed_orgs)

        if data.get("county") :
            org_queryset=org_queryset.filter(locations__county_id=data["county"]).distinct()

        if data.get("region"):
            org_queryset=org_queryset.filter(region=data["region"]).distinct()

        if data.get("q"):
            org_queryset =org_queryset.filter(Q(org_name__icontains=q) 
                                      | Q(about__icontains=q)
                                      
                                      ).distinct()
        
        volunteer_orgs = Activity.objects.volunteer().values("org_id")
        training_orgs = Activity.objects.training().values("org_id")
        
        if data.get("has_volunteer") and data.get("has_training"):
            org_queryset = org_queryset.filter(
                    Q(id__in=volunteer_orgs) |
                    Q(id__in=training_orgs)
                )

        elif data.get("has_volunteer"):
            org_queryset = org_queryset.filter(
                id__in=volunteer_orgs
            )

        elif data.get("has_training"):
            org_queryset = org_queryset.filter(
                id__in=training_orgs
            )
        if data.get("is_national"):
            org_queryset = org_queryset.filter(is_national=True)

        for org in org_queryset:
                
                sessions = Session.objects.current().filter(
                    activity__org=org
                )

                if has_volunteer and not has_training:
                    sessions = sessions.filter(activity__activity_type="v")

                elif has_training and not has_volunteer:
                    sessions = sessions.filter(activity__activity_type="t")

                # both checked -> no additional filter
                # neither checked -> no additional filter

                org.activity_cards = build_activity_cards(sessions)
    else:
         for org in org_queryset:
                
                sessions = Session.objects.current().filter(
                    activity__org=org
                )


                # both checked -> no additional filter
                # neither checked -> no additional filter

                org.activity_cards = build_activity_cards(sessions)

    followed_orgs = FollowOrg.objects.filter(profile=request.user.profile).values_list('followOrg_id', flat=True) if request.user.is_authenticated else []
    counties = County.objects.all().filter(state=state).order_by("county_name") 
    all_orgs =Organization.objects.active().visible_in(state).order_by("org_name")
    clean_get = request.GET.copy()
    clean_get.pop("page", None)

    #this is code to test the prefetch data sets.
    # for org in org_queryset[:5]:  # just first few
    #    print(org.org_name, getattr(org, 'pre_volunteer', []))
    result_count = org_queryset.count()
    
    
    return render(
        request,
        "orgs/orgs.html",
        {
            "organizations": org_queryset,
            "q": q,
            "followed_orgs": followed_orgs,
            "filter_form": OrgFilterForm(request.GET or None, state=state),
            "counties": counties,
            "query_params": clean_get,
            "orgs": all_orgs,
            "active_filters": active_filters,
            "result_count": result_count,
            
        }
    )

@login_required
def follow_org(request, org_id):
    #utility that adds an org to the orgFollowers table or removes it if it is there.
    # once done it returns from where it was called.
    next_url = request.POST.get("next") or request.GET.get("next")
    org = get_object_or_404(Organization.objects.active().visible_in(request.state), id=org_id)

    
    profile = Profile.objects.get(user=request.user)
    follow_relation, created = FollowOrg.objects.get_or_create(profile=profile, followOrg=org)
    
    if created:
        track_activity(request, "favorite_add", org=org)
    else:
        track_activity(request, "favorite_remove", org=org)
        follow_relation.delete()

    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts=None):
        return redirect(f"{next_url}#org-{org_id}")
    else:
        return redirect("landing")  # fallback

@login_required
def org_mgmt(request):
    # managing YOUR organizations - this is where you can edit them, add activities, etc.
    state = request.state
    today = timezone.localdate()
    if not request.user.is_authenticated:
        return redirect("login")

    

    managers_qs=OrgManager.objects.all().select_related("profile__user")
    activities_qs = (
        Activity.objects
        .with_active_flag()
        .annotate(
            next_session_start=Min("sessions__start")
        )
        .prefetch_related(
            Prefetch(
                "sessions",
                queryset=Session.objects.only("id", "start").order_by("start"),
                to_attr="pre_sessions"
            )
        )
        .order_by(
            "-is_active",
            F("next_session_start").asc(nulls_last=True),
        )
    )
    locations_qs = Location.objects.active()

    # is_staff gets to see all the organizations or state administrators
    if StateAdmin.objects.filter( profile=request.user.profile, state=state).exists() or request.user.is_staff:
        orgs = (Organization.objects
        .active().visible_in(state)
        .annotate(
            hasUploads =Exists(
                    ActivityUpload.objects.filter(organization=OuterRef("pk"))
                ))
        .prefetch_related(
            Prefetch(
                "locations", 
                queryset=locations_qs,
                to_attr="pre_locs"  # optional: lets you access org.active_locs
            ),
            Prefetch(
                "activities",
                queryset=activities_qs,
                to_attr="pre_activities"  # optional: access as org.active_activities
            ),
            Prefetch(
                "managed",
                queryset=managers_qs,
                to_attr="pre_mgrs"
            )
            )
        )
    # if you are not is_staff, you have to be in the OrgManagers table to see the org on this page.
    else:
        orgs = (
            Organization.objects.active()
            .filter(managed__profile=request.user.profile)
            .distinct()
            .annotate(
                has_uploads=Exists(
                    ActivityUpload.objects.filter(organization=OuterRef("pk"))
                ))
            .prefetch_related(
                Prefetch(
                    "locations",
                    queryset=locations_qs,
                    to_attr="pre_locs"  # optional: access as org.active_locs in template
                ),
                Prefetch(
                    "activities",
                    queryset=activities_qs,
                    to_attr="pre_activities"  # optional: access as org.active_activities
                ),
                Prefetch(
                    "managed",
                    queryset=managers_qs,
                    to_attr="pre_mgrs"
                )
            )
        )
    get_data = request.GET.copy()
    filter_form=OrgFilterForm(get_data or None, state=state)
    if filter_form.is_valid():
    
        data = filter_form.cleaned_data
        if data.get("org"):
            orgs=orgs.filter(id=data["org"].id)


    return render(request, "orgs/org_mgmt.html", {
        "organizations": orgs,
        "filter_form": OrgFilterForm(request.GET or None, state=state),
        "next_url": request.get_full_path(),
       
            })



def org_enroll(request):
    state=request.state
    if request.method == "POST":
        track_activity(request, "org_enroll", org=None)
        form = OrgEnrollmentForm(request.POST, state=state)
        
        if form.is_valid():
            
            enrollment = form.save(commit=False)
            enrollment.state = request.state
            if request.user.is_authenticated:
                enrollment.created_by = request.user.profile
                                                                        
            enrollment.save()
            
           
            # send email to is_staff
            staff_emails = list(
                User.objects.filter(is_staff=True)
                .exclude(email="")
                .values_list("email", flat=True)
            )
            
            safe_send_mail(
                subject="New Organization Enrollment Request",
                message=(
                    f"A new organization enrollment request has been submitted.\n\n"
                    f"Organization Name: {enrollment.org_name}\n"
                    f"Website: {enrollment.org_url}\n"
                    f"Contact Name: {enrollment.contact_name}\n"
                    f"Contact Email: {enrollment.contact_email}\n\n"
                    f"About: {enrollment.about}\n"
                    f"Review it in on your staff page."
                ),
                category="staff",
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=staff_emails,
                fail_silently=False,
            )

            return redirect("org_enroll_thanks")
        else:
            print("org_enroll form errors:", form.errors.as_json())
            print("POST data:", request.POST)
    else:
        form = OrgEnrollmentForm(state=request.state)

    return render(request, "orgs/org_enroll.html", {"form": form})

def org_enroll_thanks(request):
    return render(request, "orgs/org_enroll_thanks.html")


def accept_org_invite(request, token):
    invite = get_object_or_404(OrgInvite, token=token, accepted=False)
    
    request.session["pending_org_invite_token"]=str(invite.token)
    request.session["pending_org_invite_email"]=invite.email
    
    if not request.user.is_authenticated:
        return redirect("account_signup")
    
    if request.user.email.lower() != invite.email.lower():
        messages.error(request, "This invitation was sent to a different email address than your account email. Please log in with the correct account or contact support.")
        return redirect("account_logout")
    
    OrgManager.objects.get_or_create(profile=request.user.profile, org=invite.org, role=invite.role)

    invite.accepted = True
    invite.accepted_at = timezone.now()
    invite.save()
    messages.success(request, f"You have accepted the invitation to manage {invite.org.org_name}.")
    return redirect("org_mgmt")

def apply_pending_org_invite(request):
    token = request.session.pop("pending_org_invite_token", None)

    if not token or not request.user.is_authenticated:
        return

    invite = OrgInvite.objects.filter(token=token, accepted=False).first()

    if invite:
        OrgManager.objects.get_or_create(
            profile=request.user.profile,
            org=invite.org,
            defaults={"role": invite.role},
        )

        invite.accepted = True
        invite.accepted_at = timezone.now()
        invite.save()

def org_create(request):
    # this is the view for adding a new org - it is now an OrganizationEnrollmentRequest.
    if request.method == "POST":
        form = OrgForm(request.POST)
        if form.is_valid():
            org = form.save(commit=False)
            org.created_by = request.user.profile
            org.updated_by = request.user.profile
            org.owner = request.user.profile
            org.save()
            if not OrgManager.objects.filter(org=org, profile=request.user.profile).exists():
                OrgManager.objects.create(
                    org=org,
                    profile=request.user.profile,
                    role='owner'  # if you added the role field
                )
            return redirect("org_edit", org_id=org.id)
    else:
        form = OrgForm()
    return render(request, "orgs/org_detail.html", {
        "form": form,
        "staff": request.user.is_staff if request.user.is_authenticated else False
        })

@login_required
@org_access_required
def org_edit(request, org_id):
    
    org = request.org  # org is set by the org_access_required decorator
    is_state_admin = StateAdmin.objects.filter(
            profile=request.user.profile,
            state=request.state
        ).exists()
    
    can_delete_org = request.user.is_staff or is_state_admin             
    if request.method == "POST" :
        form= OrgForm(request.POST, instance=org)
        
        if form.is_valid() :
            org = form.save(commit=False)
            if not org.created_by:
                org.created_by = request.user.profile
            org.updated_by = request.user.profile
            org.save()
            track_activity(request, action="org_update", org=org)
            messages.success(request, "Organization added successfully.", extra_tags=f"orgmsg-{org.id}")
            return redirect(f"{reverse('org_mgmt')}#org-{org.id}")
        else:
            messages.error(request, "There are errors in the form.")

            #print("org form errors",form.errors)
            
            #print("non field error", form.non_field_errors())
            #if the forms are not valid - stay on the org_detail page.

    else:
        form=OrgForm(instance=org)
      
    # if it's just a get then display the org_detail form.    
    return render(request, "orgs/org_detail.html", {
                "org": org,
                "events": [],
                "form": form,
                "staff": request.user.is_staff if request.user.is_authenticated else False,
                "can_delete_org": can_delete_org
                })
@state_required
@org_access_required
@login_required
def org_delete(request, org_id):

    state = request.state

    is_state_admin = StateAdmin.objects.filter(
        profile=request.user.profile,
        state=state
    ).exists()

    if not (request.user.is_staff or is_state_admin):
        raise PermissionDenied

    org = get_object_or_404(
        Organization.objects.active().visible_in(state),
        pk=org_id
    )

    if request.method == "POST":

        with transaction.atomic():

            Location.objects.filter(
                org=org
            ).update(deleted=True)

            Activity.objects.filter(
                org=org
            ).update(deleted=True)

            org.deleted = True
            org.save(update_fields=["deleted"])

        messages.success(
            request,
            f"{org.org_name} and its associated locations and activities "
            "have been removed from WildPaths."
        )

        return redirect("org_mgmt")

    location_count = Location.objects.filter(
        org=org,
        deleted=False
    ).count()

    activity_count = Activity.objects.filter(
        org=org,
        deleted=False
    ).count()

    return render(request, "orgs/staff/org_delete_confirm.html", {
        "org": org,
        "location_count": location_count,
        "activity_count": activity_count,
    })

@login_required
def loc_edit(request, loc_id):
    state = request.state
    loc = get_object_or_404(Location, id=loc_id)   

    if not loc.can_edit(request.user):
        return HttpResponseForbidden()
    
    org_on_url = request.GET.get("org")
    next_url = request.GET.get("next") or request.POST.get("next")
    anchor = request.GET.get("anchor") or request.POST.get("anchor")

    
    if request.method == "POST":
        form = LocForm(request.POST, instance=loc, state=state)
        if form.is_valid():
            loc = form.save(commit=False)
            loc.updated_by = request.user.profile
            loc.save()
            track_activity(request, action="location_update", org=loc.org, location=loc)
            if next_url == "org_mgmt":
                url = reverse("org_mgmt")
                if anchor:
                    url += f"#{anchor}"
                return redirect(url)
            if next_url:
                return redirect(next_url)
        
        else:
            messages.error(request, "There are errors in the form.")

    else:
        form = LocForm(instance=loc, state = state)

    return render(request, "orgs/location_form.html", {
        "loc": loc,
        "form": form,

    })

@login_required
@org_access_required
def loc_create(request, org_id):
    state = request.state
    org = request.org  # org is set by the org_access_required decorator
    next_url="org_mgmt"
    anchor = request.GET.get("anchor") or request.POST.get("anchor")

    if request.method == "POST":
        form = LocForm(request.POST, state=state)
        if form.is_valid():
            loc = form.save(commit=False)
            loc.org = org
            loc.owner = request.user.profile
            loc.created_by = request.user.profile
            loc.updated_by = request.user.profile
            loc.save()
            track_activity(request, action="location_create", org=request.org, location=loc)
            messages.success(request, f"Location '{loc.loc_name}' created successfully!")
            if next_url == "org_mgmt":
                url = reverse("org_mgmt")
                if anchor:
                    url += f"#{anchor}"
                return redirect(url)

        else:
            messages.error(request, "There are errors in the form.")
    else:
        form = LocForm(state=state)

    return render(request, "orgs/location_form.html", {
        "form": form,
        "org": org,
        "anchor": anchor,
    })
# consider deleting this once you fully test the change.
def loc_detail(request, loc_id=None):
    state = request.state
    loc=get_object_or_404(Location, id=loc_id) if loc_id else None
    view_only= request.resolver_match.url_name =="loc_view"
    can_edit = True

    org_on_url = request.GET.get("org")
    next_url = request.GET.get("next") or request.POST.get("next")
    anchor = request.GET.get("anchor") or request.POST.get("anchor")

    if not org_on_url and not loc:
        messages.success(request, "Org context is needed for to create a new location", extra_tags=f"main-msg")
        return redirect(f"{reverse('org_mgmt')}")
    
    if request.method == "POST" and can_edit and not view_only:
        form= LocForm(request.POST, instance=loc, state=state) 
        
        if form.is_valid():
            if loc is None:
                loc = form.save(commit=False)  # get the unsaved Location instance
                loc.org_id = org_on_url
                loc.owner = request.user.profile
                loc.created_by = request.user.profile
                loc.updated_by = request.user.profile
                try:
                    loc.save()
                except IntegrityError:
                    messages.error(
                        request,
                        f"A location with these details already exists."
                    )
                    return render(request, "orgs/location_form.html", {
                        "loc": loc,
                        "form": form,
                        "view_only": view_only,
                        "can_edit": can_edit,
                        "next_url": next_url,
                        "anchor": anchor,
                    })
                messages.success(request, f"Location '{loc.loc_name}' saved successfully!")
               
            else:
                loc = form.save(commit=False)
                loc.updated_by = request.user.profile
                try:
                    loc.save()
                except IntegrityError:
                    messages.error(
                        request,
                        f"A location with these details already exists."
                    )
                    return render(request, "orgs/location_form.html", {
                        "loc": loc,
                        "form": form,
                        "view_only": view_only,
                        "can_edit": can_edit,
                        "next_url": next_url,
                        "anchor": anchor,
                    })
                
            print ("next_url is:", next_url)
            

            if next_url == "org_mgmt":
                url = reverse("org_mgmt")
                if anchor:
                    url += f"#{anchor}"
                return redirect(url)
            if next_url:
                return redirect(next_url)
        
            return redirect(f"{reverse('locations')}?view=list&loc={loc.id}")
        else:
            #print("loc form errors",form.errors)
            messages.error(request, "there are errors in the form.")
            return render(request, "orgs/location_form.html", {
                "loc": loc,
                "form": form,
                "view_only": view_only,
                "can_edit": can_edit,
                "next_url":next_url,
                "anchor":anchor,
             })
        
    else:
        if loc:  # editing existing
            form = LocForm(instance=loc, state=state)
        else:  # creating new
            
            loc = Location(org_id=org_on_url) if org_on_url else Location()
            form = LocForm(instance=loc, state=state)
                
    if view_only:
        for field in form.fields.values():
            field.disabled = True
        
    return render(request, "orgs/location_form.html", {
                "loc": loc,
                "form": form,
                "view_only": view_only,
                "can_edit": can_edit,
                "next_url":next_url,
                "anchor":anchor,
               })
    
def locations(request):
    state = request.state
    filter_params = {
        "q",
        "activity_status",
        "org",
        "loc",
        "my_orgs",
        "county",
        "region",
    }

    has_filters = any(
        request.GET.get(param)
        for param in filter_params
    )

    if not has_filters:
        track_activity(request, action="map_view")

    q = request.GET.get("q", "")
    today = timezone.now().date()
    active_filters = []

    current_session_filter = (
        Q(sessions__deleted=False) &
        Q(sessions__activity__deleted=False) &
        Q(sessions__activity__org__deleted=False) &
        (
            (
                Q(sessions__ongoing=True) &
                (
                    Q(sessions__start__isnull=True) |
                    (
                        Q(sessions__start__lte=today) &
                        (
                            Q(sessions__end__isnull=True) |
                            Q(sessions__end__gte=today)
                        )
                    )
                )
            )
            |
            (
                Q(sessions__ongoing=False) &
                Q(sessions__start__gte=today)
            )
        )
    )
   
    volunteer = Session.objects.current().for_state(state).filter(
        activity__activity_type="v",
    )

    training = Session.objects.current().for_state(state).filter(
        activity__activity_type="t",
    )
    all_sessions = Session.objects.current().for_state(state)

    queryset = (
        Location.objects
        .filter(deleted=False)
        .for_state(state) 
        .annotate(
            volunteer_count=Count(
                "sessions",
                filter=current_session_filter &
                    Q(sessions__activity__activity_type="v"),
                distinct=True,
            ),

            training_count=Count(
                "sessions",
                filter=current_session_filter &
                    Q(sessions__activity__activity_type="t"),
                distinct=True,
            ),
        )
        .order_by("loc_name")
        .select_related(
            "org",        # follow FK from Session -> Activity
        )
        .prefetch_related(
            
            Prefetch(
                "sessions",  # must match the related_name on model
                queryset=volunteer,
                to_attr="volunteer"  # this creates the attribute you reference later
            ),
            Prefetch(
                "sessions",
                queryset=training,
                to_attr="training"
            ),
            Prefetch(
                "sessions",
                queryset=all_sessions.order_by("start"),
                to_attr="all_sessions"
            ),
        ))
    
     
    get_data = request.GET.copy()
    if "activity_status" not in get_data:
        get_data["activity_status"] = "has"

    filter_form = LocFilterForm(get_data, state=state)
    
    if filter_form.is_valid():
        
        data = filter_form.cleaned_data
        today = timezone.now().date()
        activity_filter = data.get("activity_status") or "has"

        if data.get("org"):
            queryset=queryset.filter(org__id=data["org"].id)

        if data.get("loc"):
            queryset=queryset.filter(id=data["loc"].id)

        if data.get("my_orgs"):
            followed_orgs = request.user.profile.following_orgs.filter(deleted=False)
            queryset = queryset.filter(org__id__in=followed_orgs)

        if data.get("county") :
            queryset=queryset.filter(county_id=data["county"]).distinct()

        if data.get("region"):
            queryset=queryset.filter(region=data["region"]).distinct()

        if data.get("q"):
            queryset =queryset.filter(Q(loc_name__icontains=q)
                                      | Q(location_about__icontains=q)
                                      ).distinct()
            
       
            
        if activity_filter == "has":
            queryset = queryset.filter(
                Q(volunteer_count__gt=0) |
                Q(training_count__gt=0)
            )

        elif activity_filter == "volunteer":
            queryset = queryset.filter(
                volunteer_count__gt=0,
                training_count=0,
            )

        elif activity_filter == "training":
            queryset = queryset.filter(
                training_count__gt=0,
                volunteer_count=0,
            )

        elif activity_filter == "both":
            queryset = queryset.filter(
                volunteer_count__gt=0,
                training_count__gt=0,
            )

        elif activity_filter == "all":
            pass
                
            


    followed_orgs = FollowOrg.objects.filter(profile=request.user.profile).values_list('followOrg_id', flat=True) if request.user.is_authenticated else []
    counties = County.objects.filter(state=state).all()
    all_locs =Location.objects.for_state(state).filter(deleted=False).order_by("loc_name")
    clean_get = request.GET.copy()
    clean_get.pop("page", None)
    clean_get.pop("view", None)
    import json
    #print("queryset is:", queryset)
    #print("type of queryset:", type(queryset))
    json_locs = json.dumps([
        {
            "id": loc.id,
            "name": loc.loc_name,
            "latitude": loc.latitude,
            "longitude": loc.longitude,
            "county": loc.county_id.county_name if loc.county_id else "",
            "has_training": bool(loc.training),
            "has_volunteer": bool(loc.volunteer),
        }
        for loc in queryset
        if loc.latitude and loc.longitude
    ])
    result_count = queryset.count()

    for location in queryset:

        location.activity_cards = build_activity_cards(
            location.all_sessions,
            location=location,
        )
        
    return render(
        request,
        "orgs/locations.html",
        {
            "locs": queryset,
            "q": q,
            "followed_orgs": followed_orgs,
            "filter_form": filter_form,
            "counties": counties,
            "query_params": clean_get,
            "orgs": all_locs,
            "json_locs": json_locs,
            "result_count": result_count,
            "active_filters": active_filters
        }
    )

@login_required
@state_required
def staff_user_manage(request):

    target_user = None
    user_form = None
    profile_form = None
    
    created_orgs = updated_orgs = None
    created_locations = updated_locations = None
    created_activities = updated_activities = None

    selected_user_id = request.GET.get("user_id") or request.POST.get("user_id")

    if selected_user_id:
        target_user = get_object_or_404(
            User.objects.select_related("profile"),
            id=selected_user_id
        )

        profile, created = Profile.objects.get_or_create(user=target_user)

        if request.method == "POST":
            user_form = StaffUserUpdateForm(request.POST, instance=target_user)
            profile_form = StaffProfileUpdateForm(request.POST, instance=profile)

            if user_form.is_valid() and profile_form.is_valid():
                user_form.save()
                profile_form.save()
                return redirect(f"{request.path}?user_id={target_user.id}")

        else:
            user_form = StaffUserUpdateForm(instance=target_user)
            profile_form = StaffProfileUpdateForm(instance=profile)


        created_orgs = Organization.objects.filter(created_by=profile).order_by("-created_at")
        updated_orgs = Organization.objects.filter(updated_by=profile).order_by("-updated_at")

        created_locations = Location.objects.filter(created_by=profile).order_by("-created_at")
        updated_locations = Location.objects.filter(updated_by=profile).order_by("-updated_at")

        created_activities = Activity.objects.filter(created_by=profile).order_by("-created_at")
        updated_activities = Activity.objects.filter(updated_by=profile).order_by("-updated_at")

    select_form = StaffUserSelectForm(
        initial={"user_id": target_user} if target_user else None
    )
    # Get all users in last-login order
    users = (
        User.objects
        .filter(last_login__isnull=False)
        .select_related("profile")
        .order_by("-last_login")
    )

    # Build count dictionaries (6 total queries regardless of number of users)

    org_created = {
        row["created_by"]: row["cnt"]
        for row in (
            Organization.objects
            .values("created_by")
            .annotate(cnt=Count("id"))
        )
    }

    org_updated = {
        row["updated_by"]: row["cnt"]
        for row in (
            Organization.objects
            .values("updated_by")
            .annotate(cnt=Count("id"))
        )
    }

    loc_created = {
        row["created_by"]: row["cnt"]
        for row in (
            Location.objects
            .values("created_by")
            .annotate(cnt=Count("id"))
        )
    }

    loc_updated = {
        row["updated_by"]: row["cnt"]
        for row in (
            Location.objects
            .values("updated_by")
            .annotate(cnt=Count("id"))
        )
    }

    act_created = {
        row["created_by"]: row["cnt"]
        for row in (
            Activity.objects
            .values("created_by")
            .annotate(cnt=Count("id"))
        )
    }

    act_updated = {
        row["updated_by"]: row["cnt"]
        for row in (
            Activity.objects
            .values("updated_by")
            .annotate(cnt=Count("id"))
        )
    }

    # Attach counts to each user
    for user in users:

        profile = getattr(user, "profile", None)

        if profile:
            pid = profile.id

            user.org_created = org_created.get(pid, 0)
            user.org_updated = org_updated.get(pid, 0)

            user.loc_created = loc_created.get(pid, 0)
            user.loc_updated = loc_updated.get(pid, 0)

            user.act_created = act_created.get(pid, 0)
            user.act_updated = act_updated.get(pid, 0)

            user.total_updates = (
                user.org_updated +
                user.loc_updated +
                user.act_updated
            )

        else:
            user.org_created = 0
            user.org_updated = 0
            user.loc_created = 0
            user.loc_updated = 0
            user.act_created = 0
            user.act_updated = 0
            user.total_updates = 0

    return render(request, "orgs/staff/user_manage.html", {
        "users": users,
        "select_form": select_form,
        "target_user": target_user,
        "user_form": user_form,
        "profile_form": profile_form,
        "created_orgs": created_orgs,
        "updated_orgs": updated_orgs,
        "created_locations": created_locations,
        "updated_locations": updated_locations,
        "created_activities": created_activities,
        "updated_activities": updated_activities,
    })

@state_required
@login_required
def location_manage(request):
    state=request.state
    is_state_admin = (
                request.user.is_authenticated
                and request.user.profile.state_admin_roles.filter(state=state).exists()
            )
        
    if not (
                request.user.is_superuser
                or request.user.is_staff
                or is_state_admin
            ):
                raise PermissionDenied
        
    duplicate_groups = (
        Location.objects.for_state(state)
        .filter(deleted=False)
        .values("loc_name")
        .annotate(location_count=Count("id"))
        .filter(location_count__gt=1)
        .order_by("loc_name")
    )

    grouped_locations = []

    for group in duplicate_groups:
        locs = (
            Location.objects.for_state(state)
            .filter(deleted=False, loc_name=group["loc_name"])
            .select_related("org", "county_id")
            .annotate(
                session_count=Count("sessions", distinct=True),
                activity_count=Count("sessions__activity", distinct=True),
            )
            .order_by("city_name", "address", "org__org_name")
        )

        grouped_locations.append({
            "name": group["loc_name"],
            "count": group["location_count"],
            "locations": locs,
        })

    all_locations = list(
        Location.objects.for_state(state)
        .filter(deleted=False)
        .select_related("org", "county_id")
        .annotate(
            session_count=Count("sessions", distinct=True),
            activity_count=Count("sessions__activity", distinct=True),
        )
        .order_by("loc_name", "city_name", "address")
    )

    close_match_groups = []
    used_ids = set()

    for loc in all_locations:
        if loc.id in used_ids:
            continue

        matches = []

        for other in all_locations:
            if loc.id == other.id or other.id in used_ids:
                continue

            score = similarity(loc.loc_name, other.loc_name)

            if score >= 0.88:
                matches.append(other)

        if matches:
            group_locations = [loc] + matches

            for item in group_locations:
                used_ids.add(item.id)

            close_match_groups.append({
                "name": loc.loc_name,
                "count": len(group_locations),
                "locations": group_locations,
            })
    
    address_buckets = defaultdict(list)

    for loc in all_locations:
        address_key = normalize_address_key(loc)

        if address_key:
            address_buckets[address_key].append(loc)

    address_match_groups = []

    for address_key, locs in address_buckets.items():
        unique_names = {
            normalize_location_name(loc.loc_name)
            for loc in locs
            if loc.loc_name
        }

        if len(locs) > 1 and len(unique_names) > 1:
            address_match_groups.append({
                "name": locs[0].address,
                "count": len(locs),
                "locations": locs,
            })
    organizations = Organization.objects.active().visible_in(state).order_by("org_name")

    return render(request, "orgs/staff/location_manage.html", {
        "grouped_locations": grouped_locations,
        "organizations": organizations,
        "close_match_groups": close_match_groups,
        "address_match_groups": address_match_groups,
    })


@login_required
@state_required
@transaction.atomic
def location_action(request, location_id):
    state=request.state
    is_state_admin = (
                request.user.is_authenticated
                and request.user.profile.state_admin_roles.filter(state=state).exists()
            )
        
    if not (
                request.user.is_superuser
                or request.user.is_staff
                or is_state_admin
            ):
                raise PermissionDenied
        
    location = get_object_or_404(Location.objects.for_state(state).active(), id=location_id, deleted=False)

    if request.method != "POST":
        return redirect("location_manage")

    action = request.POST.get("action")


    if action == "update_org":
        org_id = request.POST.get("org_id")

        if org_id:
            org = get_object_or_404(Organization, id=org_id, deleted=False)
            location.org = org
        else:
            location.org = None

        location.save(update_fields=["org"])
        messages.success(request, f"Updated owner organization for {location.loc_name}.")

    elif action == "merge":
        merge_into_id = request.POST.get("merge_into_id")

        if not merge_into_id:
            messages.error(request, "Choose a location to merge into.")
            return redirect("location_manage")

        target = get_object_or_404(Location.objects.for_state(state).active(), id=merge_into_id, deleted=False)

        if target.id == location.id:
            messages.error(request, "You cannot merge a location into itself.")
            return redirect("location_manage")

        moved_sessions = Session.objects.filter(
            location=location,
            deleted=False,
        ).update(location=target)

        location.deleted = True
        location.save(update_fields=["deleted"])

        messages.success(
            request,
            f"Merged {location.loc_name} into {target.loc_name}. "
            f"Moved {moved_sessions} session(s)."
        )

    elif action == "delete":
        active_sessions = Session.objects.filter(
            location=location,
            deleted=False,
            activity__deleted=False,
        ).count()

        if active_sessions > 0:
            messages.error(request, "You cannot delete a location that has sessions.")
            return redirect("location_manage")

        location.deleted = True
        location.save(update_fields=["deleted"])

        messages.success(request, f"Deleted empty location: {location.loc_name}.")

    else:
        messages.error(request, "Choose an action.")

    return redirect("location_manage")


@state_required
def lookup_zip(request):
    zip_code = request.GET.get("zip_code", "")[:5]
    state_id = request.GET.get("state")

    state = State.objects.filter(pk=state_id).first() if state_id else None
    county = get_county_from_zip(zip_code, state) if state else None

    county = get_county_from_zip(zip_code, state)
    if not county:
        return JsonResponse({"found": False, "county_id": None, "region_id": None})
    if county:
        return JsonResponse({
            "found": True,
            "county_id": county.id,
            "region_id": county.region_id,
        })

def state_options(request):
    state = State.objects.filter(pk=request.GET.get("state")).first()
    if not state:
        return JsonResponse({"counties": [], "regions": []})
    counties = County.objects.filter(state=state).order_by("county_name")
    regions = Region.objects.filter(state=state).order_by("name")
    return JsonResponse({
        "counties": [{"id": c.pk, "name": c.county_name} for c in counties],
        "regions": [{"id": r.pk, "name": r.name} for r in regions],
    })

@login_required
@org_access_required
def org_set_default_location(request, org_id, loc_id):
    org = request.org  # org is set by the org_access_required decorator
    loc = get_object_or_404(Location, id=loc_id, org=org)

    org.default_location = loc
    org.save(update_fields=["default_location"])

    messages.success(request, f"{loc.loc_name} is now the default location.")
    #return redirect("org_mgmt")
    url = reverse("org_mgmt")
    return redirect(f"{url}#org-{org.id}")


    
@login_required
def profile_view(request):
    profile, created = Profile.objects.get_or_create(user=request.user)

    if request.method == "POST":
        user_form=UserForm(request.POST, instance=request.user)
        form = ProfileForm(request.POST, instance=profile)
        if form.is_valid() and user_form.is_valid():
            form.save()
            user_form.save()
            return redirect("profile")
    else:
        user_form = UserForm(instance=request.user)
        form = ProfileForm(instance=profile)

    return render(request, "orgs/profile.html", {
        "form": form,
        "user_form": user_form,})



def activities(request):
    state = request.state
    if request.get_full_path() in [
        "/activities/",
        "/activities/?activity_type=v",
        "/activities/?activity_type=t",
    ]:
        track_activity(request, action="activity_list_view")    

    q = request.GET.get("q", "")

    activity_id = request.GET.get("activity_id", "")
    current_activity = None
    active_filters = []

    if activity_id:
        current_activity = Activity.objects.for_state(state).filter(id=activity_id).first()
    
    # activities results... should i change this so we know what it is?
   
    queryset = Session.objects.current().for_state(state).select_related(
            "activity",        # follow FK from Session -> Activity
            "activity__org",   # Activity -> Organization
            "location"         # Session -> Location
        ).prefetch_related(
            "activity__categories"  # m2m from Activity -> categories
        ).order_by("ongoing","start", "activity__title").distinct()
    
    get_data = request.GET.copy()

    if "org_id" in get_data and "org" not in get_data:
        get_data["org"]=get_data["org_id"]

    if "session_format" not in get_data:
        get_data.setlist("session_format", ["i", "o", "s"])
    

    filter_form=EventFilterForm(get_data or None, state=state)
    if filter_form.is_valid():
    
        data = filter_form.cleaned_data
        if data.get("upload"):
            queryset = queryset.filter()
        if data.get("org"):
            queryset=queryset.filter(activity__org__id=data["org"].id)
            active_filters.append(f"{data['org'].org_name} ")
            
        if data.get("my_orgs"):
            followed_orgs = request.user.profile.following_orgs.filter(deleted=False)
            queryset = queryset.filter(activity__org__id__in=followed_orgs)
            
            
        if data.get("county") :
            queryset=queryset.filter(location__county_id=data["county"]).distinct()
            active_filters.append(f"{data['county']} county ")

        if data.get("region"):
            queryset=queryset.filter(location__region=data["region"]).distinct()
            active_filters.append(f"{data['region']} region ")

        if data.get("q"):
            queryset =queryset.filter(Q(activity__org__org_name__icontains=q) 
                                    | Q(activity__description__icontains=q)
                                    | Q(location__loc_name__icontains=q)
                                    | Q(activity__title__icontains=q)
                                    ).distinct()
            active_filters.append(f"{data['q']} word search ")

        if data.get("activity_type"):
            queryset=queryset.filter(activity__activity_type=data["activity_type"]).distinct()
            if data["activity_type"] == "t":
                active_filters.append("Training")
            elif data["activity_type"] == "v":
                active_filters.append("Volunteer")
            
        if data.get("time") == "dated":
            queryset = queryset.filter(ongoing=False)
            active_filters.append("Upcoming")
        elif data.get("time") == "ongoing":
            queryset = queryset.filter(ongoing=True)
            active_filters.append("Ongoing")

        if data.get("categories"):
            queryset = queryset.filter(activity__categories__id__in=data["categories"]).distinct()
            active_filters.append(f"Categories: {', '.join([str(c) for c in data['categories']])}")

        if data.get("has_cost"):
            queryset = queryset.filter(activity__has_cost=False).distinct()
            active_filters.append("Free only")

        if data.get("new"):
            two_weeks_ago = timezone.now() - timedelta(days=15)
            queryset = queryset.filter(activity__created_at__gte=two_weeks_ago)
            active_filters.append(f"Newly created")

        if data.get("start_date"):
            queryset = queryset.filter(
                Q(ongoing=False, start__gte=data["start_date"]) |
                Q(ongoing=True, end__isnull=True) |
                Q(ongoing=True, end__gte=data["start_date"])
            )
            active_filters.append(
                f"Active on or after: {data['start_date']}"
            )

        if data.get("end_date"):
            queryset = queryset.filter(
                Q(start__isnull=True) |
                Q(start__lte=data["end_date"])
            )
            active_filters.append(
                f"Active on or before: {data['end_date']}"
            )
        formats = data.get("session_format", [])
        
        # Only filter if the user has unchecked something
        if len(formats) < 3:
            
            include = []

            if "i" in formats:
                include.extend(["i", "b"])      # In-person + Hybrid

            if "o" in formats:
                include.extend(["o", "b"])      # Online + Hybrid

            if "s" in formats:
                include.append("s")             # Self-selected

            queryset = queryset.filter(
                session_format__in=include
            ).distinct()

        
    

        activity_id = request.GET.get("activity_id")

        if activity_id:
            queryset = queryset.filter(activity_id=activity_id)
            active_filters.append(f" {queryset.first().activity.title if queryset.exists() else 'N/A'}")

    clean_get = request.GET.copy()
    for p in ["page", "curr_page", "onl_page","ong_page"]:
        clean_get.pop(p, None)
    query_params = list(clean_get.lists())


    result_count = queryset.count()
    cards = build_activity_cards(queryset)
        

    # For client-side tab segmentation, pass the whole filtered queryset
    return render(request, "orgs/activities.html",{
                    "queryset": queryset,
                    "cards": cards,
                    "filter_form":filter_form,
                    "query_params": query_params,
                    "orgs": Organization.objects.active().visible_in(state).order_by("org_name"),
                    "cats": EventCategory.objects.all(),
                    "q":q, # i needed to pass this q from the filter_form so i can highlight the search text in the html,
                    "current_activity": current_activity,
                    "active_filters": active_filters,
                    "result_count": result_count,

                  } )


def activity_interest(request, activity_id):
    activity = get_object_or_404(Activity, pk=activity_id)
    track_activity(request, action="interest_click", org=activity.org, activity=activity)
    activity.interest_count += 1
    activity.save(update_fields=["interest_count"])

    return JsonResponse({"success": True})

def get_grouped_categories():
    categories = EventCategory.objects.all().order_by("name")
    grouped_categories = defaultdict(list)
    grouped_ids = {}

    for cat in categories:
        group = cat.category_class or "Other"
        grouped_categories[group].append(cat)

    for group, cats in grouped_categories.items():
        grouped_ids[group] = [str(cat.id) for cat in cats]

    return grouped_categories, grouped_ids

def user_can_edit_org(request, org):
    if not request.user.is_authenticated:
        return False
    return request.user.is_staff or org.can_edit(request.user)

def _activity_form_workflow(request, org, activity, is_new=False):
    confirm = request.POST.get("confirm_duplicate")
    grouped_categories, grouped_ids = get_grouped_categories()

    if not user_can_edit_org(request, org):
        return redirect("org_mgmt")

    
    activity_form = ActivityForm(request.POST or None,instance=activity,)

    session_formset = SessionFormSet(
        request.POST or None,
        instance=activity,
        org=org,
        prefix="sessions",
        form_kwargs={"org": org},
    )

    if request.method == "POST":
        if activity_form.is_valid() and session_formset.is_valid():
            activity = activity_form.save(commit=False)

            if is_new:
                activity.owner = request.user.profile

                if activity_form.possible_duplicate() and not confirm:
                    return render(request, "orgs/activity_form.html", {
                        "activity": activity,
                        "activity_form": activity_form,
                        "session_formset": session_formset,
                        "can_edit": True,
                        "duplicate_warning": True,
                        "grouped_categories": grouped_categories,
                        "grouped_ids": grouped_ids,
                    })

            if not activity.owner:
                activity.owner = request.user.profile
            if not activity.created_by:
                activity.created_by = request.user.profile

            activity.updated_by = request.user.profile
            activity.org = org
            activity.save()
            track_activity(request, action="activity_create" if is_new else "activity_update", org=org, activity=activity)

            activity_form.save_m2m()

            sessions = session_formset.save(commit=False)
            for s in sessions:
                if not s.created_by:
                    s.created_by = request.user.profile
                s.updated_by = request.user.profile
                s.activity = activity
                s.save()

            for s in session_formset.deleted_objects:
                s.delete()
            next_url = request.GET.get("next") or request.POST.get("next")

            # Org management workflow
            if request.GET.get("next") == "org_mgmt" or request.POST.get("next") == "org_mgmt":
                return redirect(f"{reverse('org_mgmt')}#org-{org.id}")

            # Default for everything else
            return redirect(f"{reverse('activities')}?activity_id={activity.id}")

    print("Session formset errors:", session_formset.errors)
    print("Management errors:", session_formset.management_form.errors)
    print("Main form errors:", activity_form.errors)

    return render(request, "orgs/activity_form.html", {
        "activity": activity,
        "activity_form": activity_form,
        "session_formset": session_formset,
        "can_edit": True,
        "duplicate_warning": False,
        "grouped_categories": grouped_categories,
        "grouped_ids": grouped_ids,
    })

@login_required
@org_access_required
def activity_create(request):
    
    org =request.org  # org is set by the org_access_required decorator
    activity = Activity(org=org)
    #print("launching activity create for new org", org.org_name)

    return _activity_form_workflow(
        request=request,
        org=org,
        activity=activity,
        is_new=True,
    )

@login_required
def activity_edit(request, activity_id):
    activity = get_object_or_404(Activity, id=activity_id)
    org = activity.org

    if not activity.can_edit(request.user):
        return HttpResponseForbidden()


    return _activity_form_workflow(
        request=request,
        org=org,
        activity=activity,
        is_new=False,
    )   

@login_required
def activity_delete(request,activity_id=None):
    activity = get_object_or_404(Activity, id=activity_id)
    if not activity.can_edit(request.user):
        return HttpResponseForbidden()
    
    if request.method == "POST":
        org_id = activity.org.id
        activity.deleted=True
        activity.deleted_at=timezone.now()
        activity.save()
        return redirect(f"{reverse('org_mgmt')}#org-{org_id}")

    return render(request, "orgs/_activity_confirm_delete.html", {
        "activity": activity
    })

@state_required
def location_search(request):
    state=request.state
    q = request.GET.get("q", "").lower()
    org_id = request.GET.get("org_id")
    
    locations =  Location.objects.for_state(state).filter(deleted=False)
   
    if q:
        locations = locations.filter(
        Q(loc_name__icontains=q) |
        Q(city_name__icontains=q)
    )
    if org_id:
        org_locations = locations.filter(org_id=org_id)
        other_locations = locations.exclude(org_id=org_id)
    else:
        org_locations = Location.objects.for_state(state).none()
        other_locations = locations
    
    def serialize(loc):
        return {
            "id": loc.id,
            "loc_name": loc.loc_name,
            "label": loc.loc_name,
            "city_name": loc.city_name,
            "state": loc.state_abbr,
            "org_name": loc.org.org_name if loc.org else "",
        }
    
    return JsonResponse({
        "org_locations": [serialize(l) for l in org_locations],
        "other_locations": [serialize(l) for l in other_locations],
    })

@login_required
def quick_location_create(request):
    org_id = request.GET.get("org_id") or request.POST.get("org_id")
    org = get_object_or_404(Organization, id=org_id)

    if request.method == "POST":
        form = LocModal(request.POST)

        if form.is_valid():
            location = form.save(commit=False)
            location.org = org
            location.created_by = request.user.profile
            location.updated_by = request.user.profile
            location.save()

            return JsonResponse({
                "success": True,
                "id": location.id,
                "label": location.loc_name,
                "city": location.city_name or "",
                "org_name": location.org.org_name if location.org else "",
            })

        return JsonResponse({
            "success": False,
            "errors": form.errors,
        }, status=400)

    form = LocModal()
    return render(request, "orgs/location_form_modal.html", {
        "form": form,
        "org": org,
    })

@state_required
def map_view(request):
    state = request.state
    training_qs = Activity.objects.for_state(state).training().filter(
        sessions__location=OuterRef("pk")
    )

    volunteer_qs = Activity.objects.for_state(state).volunteer().filter(
        sessions__location=OuterRef("pk")
    )

    locations_qs = Location.objects.for_state(state).filter(
        
        latitude__isnull=False,
        longitude__isnull=False,
    ).select_related("county_id").annotate(
        has_training=Exists(training_qs),
        has_volunteer=Exists(volunteer_qs),
    )
    locations_json = [
    {
        "id": loc.id,
        "name": loc.loc_name,
        "latitude": loc.latitude,
        "longitude": loc.longitude,
        "county": loc.county_id.county_name if loc.county_id else None,
        "has_training": loc.has_training,
        "has_volunteer": loc.has_volunteer,
    }
    for loc in locations_qs
    ]
    print ("location json", locations_json)
    context = {"locations": json.dumps(locations_json, cls=DjangoJSONEncoder)}
    # Render template
    county_regions = {
        c.county_name: c.region.code
            for c in County.objects.select_related("region")
            if c.region
        }
    context["county_regions"] = json.dumps(county_regions)
    print("county_regions", county_regions)
    return render(request, "orgs/_region_map.html", context)

def test_email(request):
    print("starting email test")
    context = {}
    print("DEBUG =", settings.DEBUG)
    print("EMAIL_BACKEND =", settings.EMAIL_BACKEND)

    if request.method == "POST":
        
        sendto = request.POST.get("sendto")
        
        try:
            safe_send_mail(
                subject="Test Email from Postmark",
                message="This is a test email via Postmark + Anymail.",
                from_email=None,  # uses DEFAULT_FROM_EMAIL
                recipient_list=[sendto],
                category="test",
                fail_silently=False,
            )
            context["success"] = True
            context["sendto"] = sendto

        except Exception as e:
            context["error"] = str(e)
            context["sendto"] = sendto

    else:
        # default value for first load
        context["sendto"] = "mary.eckmeier@gmail.com"

    return render(request, "orgs/test_email.html", context)




@login_required
def org_manager_add(request, org_id):
    org = get_object_or_404(Organization, pk=org_id)

    if not (
        request.user.is_staff
        or OrgManager.objects.filter(
                org=org,
                profile=request.user.profile
            ).exists()
    ):
        return HttpResponseForbidden("You do not have permission to add managers.")

    if request.method == "POST":
        form = AddOrgManagerForm(request.POST, org=org)
        if form.is_valid():
            form.save()
            messages.success(request, "Manager added.")
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, error)

    return redirect(f"{reverse('org_mgmt')}#org-{org.id}")

@login_required
def org_manager_search(request):
    q = request.GET.get("q", "").strip()
    results = []

    if q:
        profiles = (
            Profile.objects
            .select_related("user")
            .filter(
                user__email__iexact=q,
                
            )
           
        )

        for profile in profiles:
            user = profile.user
            display_name = f"{user.first_name} {user.last_name}".strip()

            results.append({
                "profile_id": profile.id,
                "email": user.email,
                "username": user.username,
                "display_name": display_name,
            })

    return JsonResponse({"results": results})

@login_required
def org_manager_delete(request, pk):
    if request.method != "POST":
        return HttpResponseForbidden("Invalid request")

    org_manager = OrgManager.objects.filter(pk=pk).select_related("org").first()
    if not org_manager:
        return redirect("org_mgmt")
    if org_manager.role == "owner":
        return HttpResponseForbidden("You cannot remove the owner of an organization.")
    
    if not (
           request.user.is_staff
           or OrgManager.objects.filter(
                   org=org_manager.org,
                   profile=request.user.profile
               ).exists()
       ):
        return HttpResponseForbidden("You do not have permission to delete this manager.") 

    if org_manager.profile_id == request.user.profile.id:
        return HttpResponseForbidden("You cannot remove yourself as a manager.")
    
    org_id = org_manager.org.id
    org_manager.delete()
    return redirect(f"{reverse('org_mgmt')}#org-{org_id}")


def debug_sessions(request):
    today = timezone.now().date()
    thirty_days_ago = timezone.now() - timedelta(days=30)

    qs = Session.objects.current().select_related(
        "activity", "activity__org"
    )

    # Toggle filters via URL params
    if request.GET.get("active") == "1":
        qs = qs.filter(
            deleted=False,
            activity__deleted=False,
            activity__org__deleted=False
        )

    if request.GET.get("upcoming") == "1":
        qs = qs.filter(start__gte=today)

    if request.GET.get("ongoing") == "1":
        qs = qs.filter(
            start__lte=today
        ).filter(
            Q(end__isnull=True) | Q(end__gte=today)
        )
    if request.GET.get("new") == "1":
        qs = qs.filter(activity__created_at__gte=thirty_days_ago).order_by('-activity__created_at', F('start').asc(nulls_first=True))

    # Optional: show only "bad" rows
    if request.GET.get("bad") == "1":
        qs = qs.filter(
            Q(deleted=True) |
            Q(activity__deleted=True) |
            Q(activity__org__deleted=True)
        )

    qs = qs.order_by("start")

    return render(request, "orgs/debug_sessions.html", {
        "sessions": qs,
        "today": today
    })



@login_required
def upload_csv(request, org_id):
    org = get_object_or_404(Organization, id=org_id)

    if not (
        OrgManager.objects.filter(org=org, profile=request.user.profile).exists()
        or request.user.is_staff
    ):
        return HttpResponseForbidden()

    if request.method == "POST":
        form = UploadFileForm(request.POST, request.FILES)

        if form.is_valid():
            upload = form.save(commit=False)
            upload.organization = org
            upload.uploaded_by = request.user

            importer = CSVImporter(upload)
            importer.read()

            if importer.errors:
                
                return render(request, "orgs/upload/upload.html", {
                    "form": form,
                    "errors": importer.errors,
                    "org": org,
                })
            upload.status = "csv_load"
            upload.save()
            return redirect("upload_map", upload_id=upload.id)

    else:
        form = UploadFileForm()

    return render(request, "orgs/upload/upload.html", {
        "form": form,
        "org": org,
        "errors": [],
    })

# Step 1: Map columns from csv to rawloaddata fields
@login_required
def upload_map(request, upload_id):
    upload = get_object_or_404(ActivityUpload, id=upload_id)
    importer = CSVImporter(upload)
    importer.read()

    if importer.errors:
        upload.status = "error"
        upload.save(update_fields=["status"])
        return render(request, "orgs/upload/upload_map.html", {
            "errors": importer.errors,
            "upload": upload,
        })

    df = importer.df
    columns = list(df.columns)

    EXCLUDE_FIELDS = ["id", "upload", "row_number", "organization", "raw_data","time_commitment", "date_description","expire_date", "validation_errors", "validate_warnings","status"]
    IMPORT_ONLY_FIELDS = ["online",]

    field_names = [
        f.name for f in RawLoadData._meta.get_fields()
        if not f.many_to_many
        and not f.one_to_many
        and f.name not in EXCLUDE_FIELDS
    ]

    field_names.extend(IMPORT_ONLY_FIELDS)
    
    dropdown_options = build_dropdown_options(columns, field_names)

    # Try automatic/default mapping first
    default_mapping = build_default_mapping(columns, field_names)
    default_errors = validate_mapping(default_mapping)
    
    mapping_complete = set(default_mapping.keys()) == set(field_names)
    
    if request.method == "GET" and not default_errors and mapping_complete:
        request.session[f"mapping_{upload_id}"] = default_mapping

        upload.status = "csv_mapped"
        upload.save(update_fields=["status"])

        return redirect("upload_stage", upload_id=upload.id)


    if request.method == "POST":
        mapping = build_mapping(request.POST, columns)
        errors = validate_mapping(mapping)
        
        if errors:
            upload.status = "error"
            upload.save(update_fields=["status"])

            return render(request, "orgs/upload/upload_map.html", {
                "errors": errors,
                "columns": columns,
                "field_names": field_names,
                "upload": upload,
                "dropdown_options": dropdown_options,
                "default_mapping": default_mapping,
            })

        request.session[f"mapping_{upload_id}"] = mapping

        upload.status = "csv_mapped"
        upload.save(update_fields=["status"])

        return redirect("upload_stage", upload_id=upload.id)

    return render(request, "orgs/upload/upload_map.html", {
        "upload": upload,
        "dropdown_options": dropdown_options,
        "errors": default_errors,
    })


# Step 2: Stage data
@login_required
def upload_stage(request, upload_id):
    print("Starting upload_stage for upload:", upload_id)
    upload = get_object_or_404(ActivityUpload, id=upload_id)

    mapping = request.session.get(f"mapping_{upload_id}")
    if not mapping:
        return redirect("upload_map", upload_id=upload.id)

    importer = CSVImporter(upload, mapping=mapping)
    def fail_upload(step):
        upload.status = "error"
        upload.save(update_fields=["status"])

        UploadLog.objects.create(
            upload=upload,
            stage="csv_load",
            step=step,
            status="error",
            source_count=RawLoadData.objects.filter(upload=upload).count(),
            created_count=0,
            warning_count=0,
            error_count=len(importer.errors),
            message="\n".join(str(e) for e in importer.errors),
        )

        return render(request, "orgs/upload/upload_review_raw.html", {
            "upload": upload,
            "errors": importer.errors,
            "warnings": importer.warnings,
        })
    importer.read()
    
    if importer.errors:
        return fail_upload("reading file")

    importer.normalize()
    if importer.errors:
        return fail_upload("normalizing data")

    importer.validate()
    if importer.errors:
        return fail_upload("validating data")
    
    try:
        importer.process()
    except Exception as e:
        importer.errors.append(str(e))
        return fail_upload("saving raw data")

    upload.status = "raw_review"
    upload.save(update_fields=["status"])
    
    UploadLog.objects.create(
                upload=upload,
                stage="review_raw",
                step="upload_stage",
                status="success",
                source_count=RawLoadData.objects.filter(upload=upload).count(),
                skipped_count=RawLoadData.objects.filter(upload=upload, status="skipped").count(),
                created_count=RawLoadData.objects.filter(upload=upload, status="valid").count(),
                warning_count=RawLoadData.objects.filter(upload=upload, status="warning").count(),
                error_count=RawLoadData.objects.filter(upload=upload, status="error").count(),
                message="\n".join(str(w) for w in importer.warnings),
            )
    return redirect("upload_review_raw", upload_id=upload.id)

# Step 3: Review Raw table/ cleanup
@login_required
def upload_review_raw(request, upload_id):
    print("Starting upload_review_raw for upload:", upload_id)

    upload = get_object_or_404(ActivityUpload, id=upload_id)

    staged_rows = RawLoadData.objects.filter(upload=upload)
    error_rows = staged_rows.filter(status="error")
    warning_rows = staged_rows.filter(status = "warning")
    skipped_rows = staged_rows.filter(status="skipped")
    accepted_rows = staged_rows.exclude(
            status__in=["warning", "error", "skipped"]
        )

    if request.method == "POST":

        action = request.POST.get("action")
        skip_ids = request.POST.getlist("skip_row")

        RawLoadData.objects.filter(
            upload=upload,
            id__in=skip_ids
        ).update(status="skipped")

        if action == "continue":
            return redirect("upload_build_pending", upload_id=upload.id)

        return redirect("upload_review_raw", upload_id=upload.id)

    return render(request, "orgs/upload/upload_review_raw.html", {
        "upload": upload,
        "staged_rows": staged_rows,

        "error_rows": error_rows,
        "warning_rows": warning_rows,
        "accepted_rows": accepted_rows,
        "skipped_rows": skipped_rows,

        "total_count": staged_rows.count(),
        "error_count": error_rows.count(),
        "warning_count": warning_rows.count(),
        "accepted_count": accepted_rows.count(),
        "skipped_count": skipped_rows.count(),
    })



@login_required
def upload_build_pending(request, upload_id):
    upload = get_object_or_404(ActivityUpload, id=upload_id)

    result = build_pending_for_upload(upload)

    if result.errors:
        upload.status = "error"
        upload.save(update_fields=["status"])

        UploadLog.objects.create(
            upload=upload,
            stage="build_pending",
            step="building pending records",
            status="error",
            source_count=RawLoadData.objects.filter(upload=upload).count(),
            created_count=0,
            warning_count=len(result.warnings),
            error_count=len(result.errors),
            message="\n".join(str(e) for e in result.errors),
        )

        pending_locations = Pending_Location.objects.filter(
            source_upload=upload
        ).prefetch_related("pending_sessions").select_related("real_location")

        return render(request, "orgs/upload/upload_review_locations.html", {
            "upload": upload,
            "pending_locations": pending_locations,
            "errors": result.errors,
            "warnings": result.warnings,
        })

    upload.status = "review_locations"
    upload.save(update_fields=["status"])

    UploadLog.objects.create(
        upload=upload,
        stage="build_pending",
        step="building pending records",
        status="success",
        source_count=RawLoadData.objects.filter(upload=upload).count(),
        created_count=Pending_Location.objects.filter(source_upload=upload).count(),
        warning_count=len(result.warnings),
        error_count=0,
        message="\n".join(str(w) for w in result.warnings),
    )

    return redirect("upload_review_locations", upload_id=upload.id)

@login_required
def upload_review_locations(request, upload_id):
    print("Starting upload_review_locations for upload:", upload_id)

    upload = get_object_or_404(ActivityUpload, id=upload_id)

    def get_pending_locations():
        return (
            Pending_Location.objects
            .filter(source_upload=upload)
            .exclude(processing_status="merged")
            .prefetch_related("pending_sessions")
            .select_related("real_location")
            .order_by("loc_name", "city_name", "address")
        )

    pending_locations = get_pending_locations()
    errors = []
    warnings = []

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "continue":
            form_errors = []
            locations = list(pending_locations)

            try:
                with transaction.atomic():
                    for location in locations:
                        decision = request.POST.get(f"decision_{location.id}")
                        merge_into_id = request.POST.get(f"merge_into_{location.id}")
                        real_location_id = request.POST.get(f"real_location_{location.id}")

                        if decision == "matched":
                            

                            location.processing_status = "matched"
                            location.save(update_fields=["processing_status"])

                        elif decision == "different":
                            if not real_location_id:
                                form_errors.append(f"{location.loc_name}: choose an existing location.")
                                continue

                            real_location = Location.objects.filter(id=real_location_id).first()

                            if not real_location:
                                form_errors.append(
                                    f"{location.loc_name}: existing Location ID {real_location_id} was not found."
                                )
                                continue

                            location.real_location = real_location
                            location.processing_status = "matched"
                            location.save(update_fields=["real_location", "processing_status"])

                        elif decision == "merge":
                            if not merge_into_id:
                                form_errors.append(f"{location.loc_name}: choose a location to merge into.")
                                continue

                            if str(location.id) == str(merge_into_id):
                                form_errors.append(f"{location.loc_name}: cannot merge a location into itself.")
                                continue

                            parent = Pending_Location.objects.filter(
                                id=merge_into_id,
                                source_upload=upload,
                            ).first()

                            if not parent:
                                form_errors.append(f"{location.loc_name}: merge location was not found.")
                                continue

                            Pending_Session.objects.filter(
                                location=location,
                                source_upload=upload,
                            ).update(location=parent)

                            location.processing_status = "merged"
                            location.save(update_fields=["processing_status"])

                        elif decision == "create":
                            location.real_location = None
                            location.processing_status = "create"
                            location.save(update_fields=["real_location", "processing_status"])
                            
                        elif decision == "skip":
                            Pending_Session.objects.filter(
                                location=location,
                                source_upload=upload,
                            ).update(location=None)

                            location.real_location = None
                            location.processing_status = "skip"
                            location.save(update_fields=["real_location", "processing_status"])

                        else:
                            form_errors.append(f"{location.loc_name}: no decision was selected.")

                    if form_errors:
                        raise ValueError("Location review has form errors.")

            except ValueError:
                upload.status="error"
                upload.save(update_fields=["status"])
                UploadLog.objects.create(
                    upload=upload,
                    stage="upload_review_locations",
                    step="location decisions",
                    status="error",
                    source_count=Pending_Location.objects.filter(source_upload=upload).count(),
                    created_count=Pending_Location.objects.filter(
                        source_upload=upload,
                        processing_status="matched",
                    ).count(),
                    merged_count=Pending_Location.objects.filter(
                        source_upload=upload,
                        processing_status="merged",
                    ).count(),
                    skipped_count=Pending_Location.objects.filter(
                        source_upload=upload,
                        processing_status="skip",
                    ).count(),
                    warning_count=0,
                    error_count=len(form_errors),
                    message="\n".join(str(e) for e in form_errors),
                )

                return render(request, "orgs/upload/upload_review_locations.html", {
                    "upload": upload,
                    "pending_locations": get_pending_locations(),
                    "errors": form_errors,
                    "warnings": warnings,
                })
            upload.status="review_locations"
            upload.save(update_fields=["status"])
            UploadLog.objects.create(
                upload=upload,
                stage="upload_review_locations",
                step="location decisions",
                status="success",
                source_count=Pending_Location.objects.filter(source_upload=upload).count(),
                created_count=Pending_Location.objects.filter(
                    source_upload=upload,
                    processing_status="matched",
                ).count(),
                merged_count=Pending_Location.objects.filter(
                    source_upload=upload,
                    processing_status="merged",
                ).count(),
                skipped_count=Pending_Location.objects.filter(
                    source_upload=upload,
                    processing_status="skip",
                ).count(),
                warning_count=0,
                error_count=0,
            )

            messages.success(request, "Location decisions saved.")
            return redirect("upload_review_locations", upload_id=upload.id)

    return render(request, "orgs/upload/upload_review_locations.html", {
        "upload": upload,
        "pending_locations": pending_locations,
        "errors": errors,
        "warnings": warnings,
    })

@login_required
def upload_review_activities(request, upload_id):
    print("Starting upload_review_activities for upload:", upload_id)

    upload = get_object_or_404(ActivityUpload, id=upload_id)

    def get_pending_sessions():
        return (
            Pending_Session.objects
            .filter(source_upload=upload)
            .select_related(
                "activity",
                "location",
                "location__real_location",
            )
            .order_by("activity__title", "start")
        )

    pending_sessions = get_pending_sessions()

    errors = []
    warnings = []

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "continue":
            skip_ids = request.POST.getlist("skip_session")

            # Reset all sessions to valid first
            Pending_Session.objects.filter(
                source_upload=upload
            ).update(processing_status="valid")

            # Then mark checked sessions as skipped
            Pending_Session.objects.filter(
                source_upload=upload,
                id__in=skip_ids,
            ).update(processing_status="skip")

            # Skip activities that now have zero publishable sessions
            activities_to_skip = (
                Pending_Activity.objects
                .filter(source_upload=upload)
                .annotate(
                    publishable_session_count=Count(
                        "pending_sessions",
                        filter=~Q(pending_sessions__processing_status="skip"),
                    )
                )
                .filter(publishable_session_count=0)
            )

            skipped_activity_count = activities_to_skip.count()
            activities_to_skip.update(processing_status="skip")

            if skipped_activity_count:
                warnings.append(
                    f"{skipped_activity_count} activity record(s) were marked skipped because all of their sessions were skipped."
                )

            # Optional safety check
            valid_session_count = Pending_Session.objects.filter(
                source_upload=upload,
                processing_status="valid",
            ).count()

            if valid_session_count == 0:
                errors.append("You cannot publish because all sessions are skipped.")

            if errors:
                upload.status="error"
                upload.save(update_fields=["status"])
                UploadLog.objects.create(
                    upload=upload,
                    stage="upload_review_activities",
                    step="activity/session decisions",
                    status="error",
                    source_count=Pending_Session.objects.filter(source_upload=upload).count(),
                    created_count=Pending_Session.objects.filter(
                        source_upload=upload,
                        processing_status="valid",
                    ).count(),
                    skipped_count=Pending_Session.objects.filter(
                        source_upload=upload,
                        processing_status="skip",
                    ).count(),
                    warning_count=len(warnings),
                    error_count=len(errors),
                    message="\n".join(str(e) for e in errors),
                )

                return render(request, "orgs/upload/upload_review_activities.html", {
                    "upload": upload,
                    "pending_sessions": get_pending_sessions(),
                    "errors": errors,
                    "warnings": warnings,
                })
            upload.status="review_activities"
            upload.save(update_fields=["status"])
            UploadLog.objects.create(
                upload=upload,
                stage="upload_review_activities",
                step="activity/session decisions",
                status="success",
                source_count=Pending_Session.objects.filter(source_upload=upload).count(),
                created_count=Pending_Session.objects.filter(
                    source_upload=upload,
                    processing_status="valid",
                ).count(),
                skipped_count=Pending_Session.objects.filter(
                    source_upload=upload,
                    processing_status="skip",
                ).count(),
                warning_count=len(warnings),
                error_count=0,
                message="\n".join(str(w) for w in warnings),
            )

            return redirect("upload_review_activities", upload_id=upload.id)

    return render(request, "orgs/upload/upload_review_activities.html", {
        "upload": upload,
        "pending_sessions": pending_sessions,
        "errors": errors,
        "warnings": warnings,
    })

# Success page
def upload_success(request, upload_id):
    upload = get_object_or_404(ActivityUpload, id=upload_id)
    track_activity(request, action="upload_success", org=upload.organization)
    return render(request, "orgs/upload/upload_success.html", {
        "upload": upload,
        "location_count": Location.objects.filter(source_upload=upload).count(),
        "activity_count": Activity.objects.filter(source_upload=upload).count(),
        "session_count": Session.objects.filter(source_upload=upload).count(),
    })


@login_required
def upload_cancel_confirm(request, upload_id):
    upload = get_object_or_404(ActivityUpload, id=upload_id)
    track_activity(request, action="upload_cancel", org=upload.organization)
    next_url = request.GET.get("next")

    if not request.user.is_staff and upload.uploaded_by != request.user:
        messages.error(request, "You do not have permission to cancel this upload.")
        return redirect("upload_dashboard")

    if request.method == "POST":

        location_count = Pending_Location.objects.filter(source_upload=upload).count()
        activity_count = Pending_Activity.objects.filter(source_upload=upload).count()
        session_count = Pending_Session.objects.filter(source_upload=upload).count()
        msg = (
            f"Deleted {location_count} locations, "
            f"{activity_count} activities, and "
            f"{session_count} sessions."
        )
        Pending_Session.objects.filter(source_upload=upload).delete()
        Pending_Activity.objects.filter(source_upload=upload).delete()
        Pending_Location.objects.filter(source_upload=upload).delete()
        RawLoadData.objects.filter(upload=upload).delete()

        upload.status = "canceled"
        upload.save(update_fields=["status"])
        UploadLog.objects.create(
                upload=upload,
                stage="cancelled",
                step="removed staging tables",
                status="cancel",
                message = msg
            )
        messages.success(request, "Upload canceled and staged records removed.")
        return redirect("upload_dashboard")

    return render(request, "orgs/upload/upload_cancel_confirm.html", {
        "upload": upload,
        "next": next_url,
    })

@login_required
def upload_rollback_confirm(request, upload_id):
    upload = get_object_or_404(ActivityUpload, id=upload_id)
    track_activity(request, action="upload_rollback", org=upload.organization)

    context = {
        "upload": upload,
        "location_count": Location.objects.filter(source_upload=upload).count(),
        "activity_count": Activity.objects.filter(source_upload=upload).count(),
        "session_count": Session.objects.filter(source_upload=upload).count(),
    }

    return render(
        request,
        "orgs/upload/upload_confirm_rollback.html",
        context,
    )

@login_required
@require_POST
def upload_rollback(request, upload_id):
    upload = get_object_or_404(ActivityUpload, id=upload_id)
    with transaction.atomic():
        location_count = Location.objects.filter(source_upload=upload).count()
        activity_count = Activity.objects.filter(source_upload=upload).count()
        session_count = Session.objects.filter(source_upload=upload).count()
        msg = (
            f"Deleted {location_count} locations, "
            f"{activity_count} activities, and "
            f"{session_count} sessions."
        )
        UploadLog.objects.create(
                upload=upload,
                stage="rollback",
                step="removed uploaded data from production",
                status="rollback",
                message = msg
            )
        Session.objects.filter(source_upload=upload).delete()
        Activity.objects.filter(source_upload=upload).delete()
        Location.objects.filter(source_upload=upload).delete()

        upload.status = "rollback"
        upload.activities_created=activity_count*-1
        upload.sessions_created = session_count*-1
        upload.locations_created = location_count*-1

        upload.save(update_fields=["status", "activities_created", "sessions_created","locations_created"])
        
        messages.success(request, "Upload rolled back successfully.")

    url = reverse("upload_dashboard")
    return redirect(f"{url}?upload={upload_id}")
    
        
def normalize(text):
    return text.strip().lower() if text else ""




@login_required
def upload_publish(request, upload_id):
    print("Starting upload_publish for upload:", upload_id)
    upload = get_object_or_404(ActivityUpload, id=upload_id)

    try:
        publish_pending_upload(upload_id, request.user.profile)
        messages.success(request, "Upload published successfully.")
        upload.status="published"
        upload.save(update_fields=["status"])
        UploadLog.objects.create(
                        upload=upload,
                        stage="Activities/Sessions",
                        step="activities published",
                        status="success",
                        source_count=RawLoadData.objects.filter(upload=upload).count(),
                        created_count=Pending_Activity.objects.filter(source_upload=upload, processing_status="valid").count(),
                        skipped_count=Pending_Activity.objects.filter(source_upload=upload, processing_status="skip").count(),
                        warning_count=0,
                        error_count=0,
                    )
        UploadLog.objects.create(
                        upload=upload,
                        stage="Locations",
                        step="locations published",
                        status="success",
                        source_count=RawLoadData.objects.filter(upload_id=upload_id).count(),
                        created_count=Pending_Location.objects.filter(source_upload=upload, processing_status="matched").count(),
                        merged_count=Pending_Location.objects.filter(source_upload=upload, processing_status="merged").count(),
                        skipped_count=Pending_Location.objects.filter(source_upload=upload, processing_status="skip").count(),
                        warning_count=0,
                        error_count=0,
                    )
        url = reverse("upload_dashboard")
        return redirect(f"{url}?upload={upload_id}")

    except Exception as e:
        print("PUBLISH ERROR:", e)
        messages.error(request, f"Upload could not be published: {e}")
        upload.status="error"
        upload.save(update_fields=["status"])
        UploadLog.objects.create(
                        upload=upload,
                        stage="Publish",
                        step="Publish Error",
                        status="error",
                        source_count=RawLoadData.objects.filter(upload_id=upload_id).count(),
                        created_count=Pending_Location.objects.filter(source_upload=upload, processing_status="matched").count(),
                        merged_count=Pending_Location.objects.filter(source_upload=upload, processing_status="merged").count(),
                        skipped_count=Pending_Location.objects.filter(source_upload=upload, processing_status="skip").count(),
                        warning_count=0,
                        error_count=0,
                    )
        return redirect("upload_review_activities", upload_id=upload_id)


@login_required
@state_required
def upload_dashboard(request):
    state = request.state
    upload_id = request.GET.get("upload")
    org_id = request.GET.get("org")

    uploads = ActivityUpload.objects.filter(
        organization__in=Organization.objects.active().visible_in(state).values("pk")
    )

    if not request.user.is_staff:
        uploads = uploads.filter(
            Q(uploaded_by=request.user) | Q(published_by=request.user.profile)
        )

    uploads = (
        uploads
        .select_related("organization", "published_by", "uploaded_by")
        .prefetch_related("stage_logs")
        .order_by("-uploaded_at")
    )

    if upload_id:
        uploads = uploads.filter(id=upload_id)
    if org_id:
        uploads = uploads.filter(organization_id=org_id)

    return render(request, "orgs/upload/upload_dashboard.html", {"uploads": uploads})

from types import SimpleNamespace
@login_required
def upload_results(request, upload_id):
    upload = get_object_or_404(ActivityUpload, id=upload_id)

   
    base_sessions = (
        Session.objects
        .filter(
            activity__source_upload=upload,
            activity__deleted=False,
            activity__org__deleted=False,
        )
        .select_related("activity", "activity__org", "location")
        .prefetch_related("activity__categories")
        .order_by("activity__title", "start")
    )

    volunteer = base_sessions.filter(activity__activity_type="v")
    training = base_sessions.filter(activity__activity_type="t")

    queryset = (
        Location.objects
        .filter(
            deleted=False,
            sessions__activity__source_upload=upload,
        )
        .distinct()
        .order_by("loc_name")
        .select_related("org")
        .prefetch_related(
            Prefetch("sessions", queryset=volunteer, to_attr="volunteer"),
            Prefetch("sessions", queryset=training, to_attr="training"),
        )
    )

    no_location_volunteer = volunteer.filter(location__isnull=True)
    no_location_training = training.filter(location__isnull=True)

    no_location = SimpleNamespace(
        id="noloc",
        loc_name="No Location",
        volunteer=list(no_location_volunteer),
        training=list(no_location_training),
    )
    locs = list(queryset)

    if no_location.volunteer or no_location.training:
            locs.append(no_location)
    cards = build_activity_cards(base_sessions)
    
    return render(request, "orgs/upload/upload_results.html", {
        "upload": upload,
        "locs": locs,
        "cards": cards,
    })

def temp(request):
    return render(request, "orgs/temp.html", {})

from django.db import DatabaseError
@login_required
@staff_member_required
def test_html(request):
    if request.method == "POST":
        action = request.POST.get("test_action")

        if action == "exception":
            raise Exception("Intentional test exception")

        elif action == "zerodivision":
            x = 1 / 0

        elif action == "database":
            raise DatabaseError("Intentional database error")


   
    return render(request, "orgs/test_html.html", {

        })


def render_markdown(request, filename):
    MD_DIR = Path(settings.BASE_DIR) / "orgs" / "docs" / "md"
    file_path = MD_DIR / f"{filename}.md"
    
    if not file_path.exists():
        raise Http404(f"{filename}.md not found at {file_path}")

    with open(file_path, "r", encoding="utf-8") as f:
        md_content = f.read()


    html = markdown.markdown(
        md_content,
        extensions=[
            "extra",      # includes tables, fenced code, etc.
        ]
    )
   
    return render(request, "orgs/static_page.html", {
        "content": html,
        "title": filename.capitalize()
    })

def feedback_view(request):
    if request.method == "POST":
        form = FeedbackForm(request.POST)
        if form.is_valid():
            form.save()
            track_activity(request, action="feedback_submitted")
            messages.success(request, "Thanks for the feedback.")
            return redirect("feedback")
    else:
        initial_url = request.GET.get("page", "")
        form = FeedbackForm(initial={"page_url": initial_url})

    return render(request, "orgs/feedback.html", {"form": form})

def calendar(request):
    state=request.state
    filter_params = [
            "q",
            "month",
            "org",
            "my_orgs",
            "county",
            "region",
            "activity_type",
            "time",
            "categories",
            "ongoing",
            "has_cost",
            "new",
            "start_date",
            "end_date",
            "activity_id",
        ]

    has_filters = any(request.GET.get(param) for param in filter_params)

    if not has_filters:
        track_activity(request, action="calendar_view")

    active_filters = []
    
    queryset = Session.objects.current().for_state(state).filter(ongoing=False).exclude(start__isnull=True).select_related(
                "activity",        # follow FK from Session -> Activity
                "activity__org",   # Activity -> Organization
                "location"         # Session -> Location
            ).prefetch_related(
                "activity__categories"  # m2m from Activity -> categories
            ).order_by("start", "activity__title").distinct()
    
    
    q = request.GET.get("q", "")
    
    get_data = request.GET.copy()    
    if "session_format" not in get_data:
            get_data.setlist("session_format", ["i", "o", "s"])
    active_filters = []
    


    filter_form=EventFilterForm(get_data or None, state=state)
    if filter_form.is_valid():
    
        data = filter_form.cleaned_data
        if data.get("upload"):
            queryset = queryset.filter()
            
        if data.get("month"):
            year, month_num = map(int, data.get("month").split("-"))
            queryset = queryset.filter( start__year=year,start__month=month_num)

        if data.get("org"):
            queryset=queryset.filter(activity__org__id=data["org"].id)
            active_filters.append(f"{data['org'].org_name} ")
            
        if data.get("my_orgs"):
            followed_orgs = request.user.profile.following_orgs.filter(deleted=False)
            queryset = queryset.filter(activity__org__id__in=followed_orgs)
            active_filters.append(f"Followed orgs ")
            
        if data.get("county") :
            queryset=queryset.filter(location__county_id=data["county"]).distinct()
            active_filters.append(f"{data['county']} county ")

        if data.get("region"):
            queryset=queryset.filter(location__region=data["region"]).distinct()
            active_filters.append(f"{data['region']} region ")

        if data.get("q"):
            queryset =queryset.filter(Q(activity__org__org_name__icontains=q) 
                                    | Q(activity__title__icontains=q)
                                    | Q(location__loc_name__icontains=q)
                                    ).distinct()
            active_filters.append(f"{data['q']} word search ")

        if data.get("activity_type"):
            queryset=queryset.filter(activity__activity_type=data["activity_type"]).distinct()
            if data["activity_type"] == "t":
                active_filters.append("Training")
            elif data["activity_type"] == "v":
                active_filters.append("Volunteer")
            
        if data.get("time") == "dated":
            queryset = queryset.filter(ongoing=False)
        elif data.get("time") == "ongoing":
            queryset = queryset.filter(ongoing=True)

        if data.get("categories"):
            queryset = queryset.filter(activity__categories__id__in=data["categories"]).distinct()
            active_filters.append(f"Categories: {', '.join([str(c) for c in data['categories']])}")

        if data.get("ongoing"):
            queryset = queryset.filter(ongoing=True)
            active_filters.append("Ongoing")

        if data.get("has_cost"):
            queryset = queryset.filter(activity__has_cost=False).distinct()
            active_filters.append("Free only")

        if data.get("new"):
            two_weeks_ago = timezone.now() - timedelta(days=15)
            queryset = queryset.filter(activity__created_at__gte=two_weeks_ago)
            active_filters.append(f"Newly created")

        if data.get("start_date"):
            queryset = queryset.filter(start__gte=data["start_date"])
            active_filters.append(f"Start on or after: {data['start_date']}")

        if data.get("end_date"):
            queryset = queryset.filter(start__lte=data["end_date"])
            active_filters.append(f"Start on or before: {data['end_date']}")

        formats = data.get("session_format", [])
        
        # Only filter if the user has unchecked something
        if len(formats) < 3:
            
            include = []

            if "i" in formats:
                include.extend(["i", "b"])      # In-person + Hybrid
                active_filters.append(f"In-person")

            if "o" in formats:
                include.extend(["o", "b"])      # Online + Hybrid
                active_filters.append(f"Online")

            if "s" in formats:
                include.append("s")             # Self-selected
                active_filters.append(f"Self selected locations")

            queryset = queryset.filter(
                session_format__in=include
            ).distinct()
            
            
    

        activity_id = request.GET.get("activity_id")

        if activity_id:
            queryset = queryset.filter(activity_id=activity_id)
            active_filters.append(f" {queryset.first().activity.title if queryset.exists() else 'N/A'}")

    clean_get = request.GET.copy()
    for p in ["page", "curr_page", "onl_page","ong_page"]:
        clean_get.pop(p, None)
    
    calendar = OrderedDict()

    for session in queryset:
        start_date = session.start
        end_date = session.end if session.end else start_date

        current_date = start_date

        while current_date <= end_date:
            month_key = current_date.strftime("%B %Y")
            day_key = current_date

            if month_key not in calendar:
                calendar[month_key] = OrderedDict()

            if day_key not in calendar[month_key]:
                calendar[month_key][day_key] = []

            calendar[month_key][day_key].append(session)

            current_date += timedelta(days=1)


    result_count = queryset.count()
    return render(request, "orgs/calendar.html", {
        "filter_form":filter_form,
        "query_params": clean_get,
        "orgs": Organization.objects.active().visible_in(state).order_by("org_name"),
        "cats": EventCategory.objects.all(),
        "q":q, # i needed to pass this q from the filter_form so i can highlight the search text in the html,
        "calendar": calendar,
        "active_filters": active_filters,
        "result_count": result_count,
    })




def act_loc_panel(request, location_id, activity_id):

    activity = get_object_or_404(Activity, pk=activity_id)

    if location_id == 0:
        location = None
        sessions = Session.objects.current().filter(
            activity_id=activity_id,
            location__isnull=True,
        )
    else:
        location = get_object_or_404(Location.objects.for_state(request.state).active(), pk=location_id)
        sessions = Session.objects.current().filter(
            activity_id=activity_id,
            location_id=location_id,
        )

    can_edit = activity.can_edit(request.user)

    cards = build_activity_cards(sessions, location=location)

    if not cards:
        return HttpResponseNotFound("No activity details found.")

    return render(
        request,
        "orgs/_act_by_location.html",
        {
            "card": cards[0],
            "page_type": "location",
            "can_edit": can_edit,
            "description_expanded": True,
        },
    )

import feedparser

def news(request):
    articles = []
    feed_list = Organization.objects.for_state(request.state).filter(news_source="rss")
    for each in feed_list:
        feed = feedparser.parse(each.news_url)

        for entry in feed.entries[:10]:

            published = None
            if entry.get("published_parsed"):
                published = datetime.datetime(*entry.published_parsed[:6])

            articles.append({
                "title": entry.title,
                "link": entry.link,
                "published": entry.get("published"),
                "published_sort": published,
                "summary": entry.get("summary", ""),
                "organization": each.org_name,
            })

    articles.sort(
        key=lambda a: a["published_sort"] or datetime.datetime.min,
        reverse=True
    )

    return render(
        request,
        "orgs/news.html",
        {
            "articles": articles,
        },
    )



@state_required
def staff_dashboard(request):
    """
    Administrative dashboard summarizing the health of WildPaths.
    """

    state = request.state

    is_state_admin = (
        request.user.is_authenticated
        and request.user.profile.state_admin_roles.filter(state=state).exists()
    )

    if not (
        request.user.is_superuser
        or request.user.is_staff
        or is_state_admin
    ):
        raise PermissionDenied


    context = build_dashboard(state)

    return render(
        request,
        "orgs/staff/dashboard.html",
        context,
    )

@login_required
def staff_landing(request):
    return render(request, "orgs/staff/staff_landing.html")
    
@state_required
def county_list(request):
    state = request.state
    regions = (
        Region.objects.filter(state=state)
        .prefetch_related("counties")
        .exclude(counties__isnull=True)
        .order_by("name")
    )

    return render(request, "orgs/county_by_region.html", {
        "regions": regions,
    })


@state_required
def staff_region(request):
    state = request.state

    if request.method == "POST":
        action = request.POST.get("action")

        # CREATE A REGION
        if action == "create_region":
            region_form = RegionForm(request.POST, state=state)

            if region_form.is_valid():
                region = region_form.save(commit=False)
                region.state = state
                region.map_filename = (
                    f"{state.abbr.lower()}_{region.code.lower()}.png"
                )
                region.save()

                messages.success(
                    request,
                    f"{region.name} region created successfully."
                )
                return redirect("staff_region")

        # ASSIGN A COUNTY TO A REGION
        elif action == "assign_county":
            county = get_object_or_404(
                County,
                pk=request.POST.get("county_id"),
                state=state,
            )

            region = get_object_or_404(
                Region.objects.exclude(code="St"),
                pk=request.POST.get("region_id"),
                state=state,
            )

            county.region = region
            county.save(update_fields=["region"])

            messages.success(
                request,
                f"{county.county_name} assigned to {region.name}."
            )
            return redirect("staff_region")

        # REMOVE A COUNTY FROM ITS REGION
        elif action == "remove_county":
            county = get_object_or_404(
                County,
                pk=request.POST.get("county_id"),
                state=state,
            )

            region = get_object_or_404(
                Region.objects.exclude(code="St"),
                pk=request.POST.get("region_id"),
                state=state,
            )

            if county.region_id == region.id:
                county.region = None
                county.save(update_fields=["region"])

                messages.success(
                    request,
                    f"{county.county_name} removed from {region.name}."
                )

            return redirect("staff_region")

        else:
            region_form = RegionForm(state=state)

    else:
        region_form = RegionForm(state=state)

    regions = (
        Region.objects
        .filter(state=state)
        .exclude(code="St")
        .prefetch_related("counties")
        .order_by("name")
    )

    counties = (
        County.objects
        .filter(state=state)
        .select_related("region")
        .order_by("county_name")
    )

    unassigned_counties = counties.filter(region__isnull=True)

    return render(
        request,
        "orgs/staff/region.html",
        {
            "state": state,
            "regions": regions,
            "counties": counties,
            "unassigned_counties": unassigned_counties,
            "region_form": region_form,
        },
    )


@login_required
def staff_orgs_nomgr(request):
    state=request.state
    is_state_admin = (
            request.user.is_authenticated
            and request.user.profile.state_admin_roles.filter(state=state).exists()
        )
    
    if not (
            request.user.is_superuser
            or request.user.is_staff
            or is_state_admin
        ):
            raise PermissionDenied
    
    orgs = OrganizationEnrollmentRequest.objects.filter(
                status="a",
                created_org__isnull=False,
                created_org__managed__isnull=True,
                created_org__in=Organization.objects.active().visible_in(state).values("pk"),
            ).select_related(
                "created_org",
               
            )
    return render(request, "orgs/staff/orgs_nomgr.html", {
                    "orgs": orgs,
                })

@state_required
def staff_clicked_activities(request):
    state = request.state
    is_state_admin = (
            request.user.is_authenticated
            and request.user.profile.state_admin_roles.filter(state=state).exists()
        )
    
    if not (
            request.user.is_superuser
            or request.user.is_staff
            or is_state_admin
        ):
            raise PermissionDenied
    
    days = int(request.GET.get("days", 30))
    since = timezone.now() - timedelta(days=days)

    clicks = ActivityLog.objects.filter(
        action="interest_click",
        created_at__gte=since,
        activity__deleted=False,
        org__in=Organization.objects.active().visible_in(state).values("pk"),
    )

    def top(field, n=10):
        return (
            clicks.exclude(**{f"{field}__isnull": True,})
            .values(label=F(field))
            .annotate(total=Count("id"),
                      visitors=Count("session_key", distinct=True))
            .order_by("-total")[:n]
        )

    return render(request, "orgs/staff/clicked_activities.html", {
        "days": days,
        "total_clicks": clicks.count(),
        "total_visitors": clicks.values("session_key").distinct().count(),
        "by_org": top("org__org_name"),
        "by_activity": top("activity__title"),
        "by_county": top("activity__sessions__location__county_id__county_name"),
        "by_region": top("activity__sessions__location__region__name"),
    })

@state_required
def staff_clicked_actions(request):
    state = request.state
    is_state_admin = (
            request.user.is_authenticated
            and request.user.profile.state_admin_roles.filter(state=state).exists()
        )
    
    if not (
            request.user.is_superuser
            or request.user.is_staff
            or is_state_admin
        ):
            raise PermissionDenied
    days = int(request.GET.get("days", 30))
    since = timezone.now() - timedelta(days=days)

    clicks = ActivityLog.objects.filter(
        state=state,
        created_at__gte=since,
        
    )

    ACTION_LABELS = dict(ActivityLog.ACTION_CHOICES)

    rows = (
        clicks.values("action")
        .annotate(total=Count("id"),
                visitors=Count("session_key", distinct=True))
        .order_by("-total")
    )
    by_actions = [
        {"label": ACTION_LABELS.get(r["action"], r["action"]),
        "total": r["total"], "visitors": r["visitors"]}
        for r in rows
    ]
    return render(request, "orgs/staff/clicked_actions.html", {
        "days": days,
        "total_clicks": clicks.count(),
        "total_visitors": clicks.values("session_key").distinct().count(),
        "by_actions": by_actions,
    })


@login_required
def staff_activitylog(request):
    state=request.state
    is_state_admin = (
                request.user.is_authenticated
                and request.user.profile.state_admin_roles.filter(state=state).exists()
            )
        
    if not (
                request.user.is_superuser
                or request.user.is_staff
                or is_state_admin
            ):
                raise PermissionDenied
        
    is_state_admin = (
            request.user.is_authenticated
            and request.user.profile.state_admin_roles.filter(state=state).exists()
        )
    
    if not (
            request.user.is_superuser
            or request.user.is_staff
            or is_state_admin
        ):
            raise PermissionDenied
    
    action_counts = (
        ActivityLog.objects
        .annotate(date=TruncDate("created_at"))
        .values("date", "action")
        .annotate(count=Count("id"))
        .order_by( "action", "date")
    )
        
    return render(request, "orgs/staff/activity_log.html", {
        "action_counts": action_counts,
    })


@login_required
def location_latlng(request):
    state=request.state
    is_state_admin = (
        request.user.is_authenticated
        and request.user.profile.state_admin_roles.filter(state=state).exists()
    )

    if not (
        request.user.is_superuser
        or request.user.is_staff
        or is_state_admin
    ):
        raise PermissionDenied
    if request.method == "POST":
        location_id = request.POST.get("location_id")
        new_status = request.POST.get("geocode_status")

        valid_statuses = dict(
            Location._meta.get_field("geocode_status").choices
        )

        if new_status in valid_statuses:
            Location.objects.for_state(state).filter(
                pk=location_id
            ).update(geocode_status=new_status)

        return HttpResponseRedirect(request.path)
    
    status_order = {
        "pending": 1,
        "review": 2,
        "not_found": 3,
        "found": 4,
        "skip": 5,
        
    }
    locations = Location.objects.for_state(state).filter(
    ).order_by("geocode_checked_at")

    locations = sorted(
        locations,
        key=lambda loc: (
                status_order.get(loc.geocode_status, 99),
                loc.loc_name
            )
        )
    return render(request, "orgs/staff/location_latlng.html", {
        "locations": locations,
        "status_choices": Location._meta.get_field("geocode_status").choices,
    })

@superuser_required
def staff_state_summary(request):
    days = int(request.GET.get("days", 30))
    now = timezone.now()
    since = now - timedelta(days=days)
    prev_since = since - timedelta(days=days)

    rows = []
    for state in State.objects.order_by("-is_active", "name"):
        org_ids = Organization.objects.active().visible_in(state).values("pk")
        activities = Activity.objects.filter(deleted=False, org__in=org_ids)

        # activities by type (v = volunteer, t = learn)
        type_counts = dict(
            activities.values_list("activity_type").annotate(n=Count("id"))
        )

        upcoming = Session.objects.filter(
            activity__in=activities.values("pk"), start__gte=now
        ).count()

        # unique visitors this period vs. the previous period of the same length
        logs = ActivityLog.objects.filter(state=state, session_key__isnull=False)
        visitors = (logs.filter(created_at__gte=since)
                        .values("session_key").distinct().count())
        prev_visitors = (logs.filter(created_at__gte=prev_since, created_at__lt=since)
                             .values("session_key").distinct().count())
        trend = (round((visitors - prev_visitors) * 100 / prev_visitors)
                 if prev_visitors else None)

        rows.append({
            "state": state,
            "orgs": Organization.objects.active().visible_in(state).count(),
            "volunteer": type_counts.get("v", 0),
            "learn": type_counts.get("t", 0),
            "upcoming": upcoming,
            "visitors": visitors,
            "trend": trend,
            "last_update": activities.aggregate(last=Max("updated_at"))["last"],
        })

    return render(request, "orgs/staff/state_summary.html", {
        "days": days,
        "rows": rows,
    })


@login_required
@user_passes_test(lambda u: u.is_superuser)
def system_dashboard(request):

    days = request.GET.get("days", "30")

    try:
        days = int(days)
    except (TypeError, ValueError):
        days = 30

    if days not in (7, 30, 90, 365):
        days = 30

    dashboard = build_system_dashboard(days=days)
    backup_status = get_backup_status("prod")

    if backup_status and backup_status.get("last_success"):
        completed_at = backup_status["last_success"].get("completed_at")
    if completed_at:
        completed_at = datetime.fromisoformat(completed_at)

        backup_status["last_success"]["completed_at"] = completed_at

        age = timezone.now() - completed_at
        backup_status["age_hours"] = round(
            age.total_seconds() / 3600, 1
        )
        if (
            backup_status.get("last_attempt", {}).get("status")
            == "failed"
        ):
            backup_status["health"] = "danger"
        elif age.total_seconds() >= 24 * 3600:
            backup_status["health"] = "warning"
        else:
            backup_status["health"] = "success"

    elif backup_status is not None:
        backup_status["health"] = "danger"
    else:
        backup_status = {"health": "unavailable"}

    return render(
        request,
        "orgs/staff/system_dashboard.html",
        {
            "dashboard": dashboard,
            "backup_status": backup_status,
            "days": days,
        },
    )