import code
import re
import secrets
import uuid
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models import Q, SET_NULL, Exists, OuterRef
from django.utils import timezone
from django.utils.timezone import now
from datetime import timedelta

from django.core.exceptions import ValidationError
from datetime import date, timedelta
from django.conf import settings
from orgs.services.helper_function import build_location_fingerprint
from itertools import groupby
from .utils import safe_send_mail

# fixed lists:
#-------------------------------------------------------    



ADDRESS_MAP = {
    "street": "st",
    "st.": "st",
    "road": "rd",
    "avenue": "ave",
    "drive": "dr",
    "lane": "ln",
    "boulevard": "blvd",
    "court": "ct",
}
# functions to help with matching and loading locations
#-------------------------------------------------------
from orgs.services.helper_function import *


#actual classes for models
#-------------------------------------------------------

# New MAJOR implementation allowing for multiple states in the app and database.
class State(models.Model):
    name = models.CharField(max_length=50, unique=True)
    abbr = models.CharField(max_length=2, unique=True)
    slug = models.SlugField(unique=True)
    fips = models.CharField(max_length=2, unique=True)
    is_active = models.BooleanField(default=False)
    domain = models.CharField(max_length=100, blank=True)
    map_center_lat = models.FloatField(null=True, blank=True)
    map_center_lng = models.FloatField(null=True, blank=True)
    map_zoom = models.PositiveSmallIntegerField(default=7)
    contact_email = models.EmailField(blank=True)
    org_name = models.CharField(max_length=255, default="", blank=True)
    org_url = models.URLField(max_length=200, default="", blank=True)
    logo = models.CharField(
        max_length=200, blank=True,
        help_text="Static path, e.g. img/logos/wi.png",
    )
    brand_color = models.CharField(
        max_length=7, blank=True,
        help_text="Hex color, e.g. #1b5e20",
    )
    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


    
class ZipToCounty (models.Model):
    zip=models.CharField(max_length=5)
    county=models.ForeignKey("County", on_delete=models.CASCADE, related_name="zips")
    state = models.ForeignKey("State", on_delete=models.PROTECT, related_name="zips")
    share = models.DecimalField(max_digits=5, decimal_places=4, null=True, blank=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["zip", "state"], name="uniq_zip_per_state")]

    def __str__(self):
        return self.zip
     
class Commitment(models.Model):
    time= models.CharField(max_length=50)

    def __str__(self):
        return self.time

class EventCategory(models.Model):
    name=models.CharField(max_length=50, unique=True)
    description=models.CharField(max_length=200, blank=True, null=True)
    category_class = models.CharField(max_length=200, blank=True, null=True)
    cat_code = models.CharField(max_length=3, blank=True, null=True)
    class Meta:
        ordering =["name"]

    def __str__(self):
        return self.name

class Region(models.Model):
    code = models.CharField(max_length=2)
    state = models.ForeignKey("State", null=True, blank=True, on_delete=models.PROTECT, related_name="regions")
    name = models.CharField(max_length=100)
    map_filename = models.CharField(max_length=100)

    def __str__(self):
        return self.name
    @property
    def map_image(self):
        return f"orgs/region_maps/{self.code.lower()}.png"
    
    class Meta:
        ordering = ["name"]
        constraints = [
        models.UniqueConstraint(fields=["state", "code"], name="uniq_region_code_per_state"), ]

class County(models.Model):
    county_name=models.CharField(max_length=100)
    region = models.ForeignKey(Region, on_delete=models.PROTECT, related_name="counties", null=True, blank=True)
    state = models.ForeignKey("State", null=True, blank=True, on_delete=models.PROTECT, related_name="counties")
    fips = models.CharField(max_length=5, unique=True,blank=True, null=True)

    class Meta:
        ordering = ["county_name"]
        constraints = [
            models.UniqueConstraint(fields=["state", "county_name"], name="uniq_county_name_per_state"),
         ]
            
    def __str__(self):
        return self.county_name


        
class User(AbstractUser):
    pass

class Profile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    bio=models.TextField(blank=True)
    is_master_naturalist = models.BooleanField(default=False)
    my_state = models.ForeignKey("State", null=True, blank=True, on_delete=models.SET_NULL, related_name="profiles")

    my_region = models.ForeignKey( Region, null=True, blank=True, on_delete=models.SET_NULL)
     # Personalization Toggles
    include_online = models.BooleanField(default=True)
    terms_accepted_at = models.DateTimeField(null=True, blank=True)
    
    def __str__(self):
        return f'{self.user.username}'
    
    @property
    def following_orgs(self):
        return Organization.objects.filter(following__profile=self)
    
    def following_count(self):
        return self.following.count()
    
    def has_published_uploads(self):
        return self.published_uploads.exists()
    
    @property
    def is_org_manager(self):
        return self.managers.exists()


class StateAdmin(models.Model):
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name="state_admin_roles")
    state = models.ForeignKey(State, on_delete=models.CASCADE, related_name="admins")

    class Meta:
        unique_together = ("profile", "state")

    def __str__(self):
        return f"{self.profile} administers {self.state}"
    

class OrgQuerySet(models.QuerySet):
    def active(self):
        return self.filter(deleted=False)

    def visible_in(self, state):
        return self.filter(
            Q(home_state=state) | Q(states_served=state) | Q(is_national=True)
        ).distinct()
    
class Organization(models.Model):
    org_name = models.CharField(max_length=255, unique=True)

    org_url = models.URLField(max_length=200, default="", blank=True)
    host = models.BooleanField(default=False)
    about = models.TextField(default ="" , blank=True)
    home_state = models.ForeignKey("State", null=True, blank=True, on_delete=models.PROTECT, related_name="home_orgs")
    is_national = models.BooleanField(default=False)
    states_served = models.ManyToManyField("State", blank=True, related_name="orgs_serving")

    region = models.ForeignKey( Region, null=True, blank=True, on_delete=models.SET_NULL)
    training_url = models.URLField(max_length=200, default="", blank=True)
    volunteer_url = models.URLField(max_length=200, default="", blank=True)
    news_source = models.CharField(max_length=20, choices=[
                ("none", "None"),
                ("rss", "RSS Feed"),
                ("newspage", "News Page"),
                ("email_newsletter","Email Newsletter"),
        ],
        default="none",
    )
    news_url=models.URLField(max_length=500, default="", blank=True)
    default_location = models.ForeignKey("Location", on_delete=models.SET_NULL, null=True, blank=True, related_name="default_for_org")
    example_org = models.BooleanField(default=False)
    deleted=models.BooleanField(default=False)
    deleted_at = models.DateTimeField( null=True, blank=True)
    created_by =models.ForeignKey(Profile, on_delete=models.SET_NULL, blank=True, null=True, related_name="created_orgs")
    created_at =models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name="updated_orgs")
    updated_at = models.DateTimeField(auto_now=True)

    objects=OrgQuerySet().as_manager() 
    all_objects= models.Manager()

    class Meta:
        ordering = ["org_name"]

    def __str__(self):
        return self.org_name
    
    def follower_count(self):
        return self.following.count()

    
    def can_edit(self, user):
        if not user.is_authenticated:
            return False
        return (
            user.is_staff
            or self.managed.filter(profile=user.profile,
                                          role__in=["owner","admin","editor"]).exists()
    )


    def save(self, *args, **kwargs):
        self.org_url = normalize_url(self.org_url)
        self.volunteer_url = normalize_url(self.volunteer_url)
        self.training_url = normalize_url(self.training_url)

        super().save(*args, **kwargs)




class OrganizationEnrollmentRequest(models.Model):
    org_name = models.CharField(max_length=255)
    org_url = models.URLField(blank=True)
    volunteer_url = models.URLField(blank=True)
    training_url = models.URLField(blank=True)
    news_source = models.CharField(max_length=20, choices=[
                ("none", "None"),
                ("rss", "RSS Feed"),
                ("newspage", "News Page"),
                ("email_newsletter","Email Newsletter"),
            ],
            default="none",
        )
    news_url = models.URLField(max_length=500, default="", blank=True)
    about = models.TextField(blank=True)
    state = models.ForeignKey("State", null=True, blank=True, on_delete=models.SET_NULL, related_name="enrollment_requests")
    region = models.ForeignKey(Region,null=True, blank=True, on_delete=models.SET_NULL)
    contact_name = models.CharField(max_length=255)
    contact_email = models.EmailField()
    contact_title = models.CharField(max_length=255, blank=True)
    authorized = models.BooleanField(default=False)
    message = models.TextField(blank=True)
    location_name = models.CharField(max_length=255, blank=True)
    address= models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100, blank=True)
    zip = models.CharField(max_length=10, blank=True)

    status = models.CharField(
        max_length=1,
        choices=[
            ("p", "Pending"),
            ("a", "Approved"),
            ("d", "Denied"),
        ],
        default="p",
    )

    created_org = models.ForeignKey(
        "Organization",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reviewed_org_enrollment_requests",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    def save(self, *args, **kwargs):
        self.org_url = normalize_url(self.org_url)
        self.volunteer_url = normalize_url(self.volunteer_url)
        self.training_url = normalize_url(self.training_url)

        super().save(*args, **kwargs)

class OrgInvite(models.Model):
    org = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="invites")
    email = models.EmailField()
    role = models.CharField(max_length=20, choices=[
            ("owner", "Owner"),
            ("admin", "Admin"),
            ("editor", "Editor"),
        ],
        default="owner",
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    accepted=models.BooleanField(default=False)
    accepted_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
    Profile,
    null=True,
    blank=True,
    on_delete=models.SET_NULL,
)

    def __str__(self):
        return f"{self.email} invite for {self.org.org_name}"
    @property
    def is_used(self):
        return self.accepted 
    
class FollowOrg(models.Model):
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='followers')
    followOrg = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='following')

    def __str__(self):
        return f'{self.profile.user.username} follows {self.followOrg.org_name}'

class OrgManager(models.Model):
    profile = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='managers')   
    org = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name='managed')
    ROLE_CHOICES = [
        ("owner", "Owner"),
        ("admin", "Admin"),
        ("editor", "Editor"),
    ]
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default="editor")

    class Meta:
        unique_together = ("profile", "org")

    def __str__(self):
        return f'{self.profile.user.username} manages {self.org.org_name}'

class ActivityUpload(models.Model):
    STATUS_CHOICES = [
        ("csv_load", "CSV load"),
        ("csv_mapped", "Mapped columns"),
        ("staged", "Raw data staged"),
        ("raw_review", "Raw data has been reviewed"),
        ("build_pending", "Pending records built"),
        ("review_locations", "Reviewing Pending locations"),
        ("review_activities", "Reviewing Pending activities"),
        ("published", "Published"),
        ("rollback", "Published records rolled back"),
        ("error", "Error"),
        ("canceled", "Canceled before publish"),
    ]
    uploaded_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name ="uploads")
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="uploads", blank=True, null=True)
    file = models.FileField(upload_to="uploads/")
    uploaded_at = models.DateTimeField(auto_now_add=True)
    processed = models.BooleanField(default=False)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="csv_load")  # raw_warning, raw_review, error, pending_review, published
    notes = models.TextField(blank=True)
    published_by = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name="published_uploads")
    published_at = models.DateTimeField(null=True, blank=True)
    locations_created = models.IntegerField(default=0)
    locations_matched = models.PositiveIntegerField(default=0)
    locations_skipped = models.PositiveIntegerField(default=0)
    locations_merged = models.PositiveIntegerField(default=0)
    activities_created = models.IntegerField(default=0)
    activities_skipped = models.PositiveIntegerField(default=0)
    sessions_created = models.IntegerField(default=0)
    sessions_skipped = models.PositiveIntegerField(default=0)
    load_errors = models.JSONField(default=list, blank=True)
    database_error_count = models.IntegerField(default=0)
    load_messages =  models.JSONField(default=list, blank=True)
    def __str__(self):
        return f"{self.file.name} ({self.uploaded_at}, {self.id})"

class UploadLog(models.Model):
    upload = models.ForeignKey(ActivityUpload, on_delete=models.CASCADE,related_name="stage_logs")

    stage = models.CharField(max_length=50)
    step = models.CharField(max_length=50, blank=True)  # optional finer-grained step within stage
    status = models.CharField( max_length=20, choices=[
            ("started", "Started"),
            ("success", "Success"),
            ("warning", "Warning"),
            ("error", "Error"),],)

    source_count = models.IntegerField(default=0)
    created_count = models.IntegerField(default=0)
    matched_count = models.IntegerField(default=0)
    merged_count = models.IntegerField(default=0)
    skipped_count = models.IntegerField(default=0)
    warning_count = models.IntegerField(default=0)
    error_count = models.IntegerField(default=0)

    message = models.TextField(blank=True)
    details = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

class LocationQuerySet(models.QuerySet):
    def active(self):
        return self.filter(deleted=False,
                           org__deleted=False)
    
    def for_state(self, state):
        from .models import Organization
        return self.filter(
            org__in=Organization.objects.active().visible_in(state).values("pk")
        )
    
class Location(models.Model):
    org = models.ForeignKey(Organization, on_delete=models.SET_NULL, related_name="locations", blank=True, null=True)
    loc_name= models.CharField(max_length=255,help_text="Your location can be used system-wide. You may want to include your organization name to help make it unique e.g., 'MyOrg Main Location'.")
    physical_location = models.BooleanField(default=True)
    address = models.CharField(max_length=255, default ='', blank=True, null=True)
    city_name = models.CharField(max_length=255, blank=True,null=True )
    county_id = models.ForeignKey(County, blank=True, null=True, on_delete=models.SET_NULL, related_name="locations")
    region = models.ForeignKey( Region, null=True, blank=True, on_delete=models.SET_NULL)
    us_state = models.ForeignKey("State", null=True, blank=True, on_delete=models.PROTECT, related_name="locations")
    zip_code = models.CharField(max_length=20, blank=True)
    org_loc_url = models.URLField(max_length=255, default="", blank=True)
    location_about = models.TextField(default="", blank=True )
    contact_email = models.EmailField(default="", blank=True)
    deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField( null=True, blank=True)
    created_by =models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, related_name="created_locations")
    created_at =models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, related_name="updated_locations")
    updated_at = models.DateTimeField(auto_now=True)
    source_upload = models.ForeignKey(ActivityUpload, null=True, blank=True, on_delete=SET_NULL)

     # 👇 MACHINE FIELDS
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    norm_loc_name = models.CharField(max_length=255, blank=True)
    norm_address = models.CharField(max_length=255, blank=True)
    norm_city = models.CharField(max_length=100, blank=True)
    norm_state = models.CharField(max_length=2, blank=True)

    fingerprint = models.CharField(max_length=500, unique=True, blank=True, null=True, db_index=True)
    geocode_status = models.CharField( max_length=15,choices=[
                            ("pending", "Pending"),
                            ("found", "Coordinates Found"),
                            ("review", "Needs Manual Review"),
                            ("not_found", "Not Found"),
                            ("skip", "Do Not Geocode"),
                        ]
            ,default="pending",)

    geocode_checked_at = models.DateTimeField( null=True, blank=True,    )
    objects = LocationQuerySet().as_manager()       # default behavior
    all_objects = models.Manager()

    def build_fingerprint(self):
        return build_location_fingerprint(
           
            loc_name=self.norm_loc_name,
            address=self.norm_address,
            city_name=self.norm_city,
            state=self.norm_state,
        )
        
    def save(self, *args, **kwargs):
        # Check whether any geocoding-related fields changed
        address_changed = False

        if self.pk:
            old = Location.all_objects.filter(pk=self.pk).values(
                "loc_name",
                "address",
                "city_name",
                "county_id",
                "zip_code",
                "us_state_id",
            ).first()

            if old:
                address_changed = (
                    old["loc_name"] != self.loc_name
                    or old["address"] != self.address
                    or old["city_name"] != self.city_name
                    or old["county_id"] != self.county_id_id
                    or old["zip_code"] != self.zip_code
                    or old["us_state_id"] != self.us_state_id
                )

        # If the location details changed, geocoding must be done again
        if address_changed:
            self.latitude = None
            self.longitude = None
            self.geocode_status = "pending"
            self.geocode_checked_at = None
        elif self.latitude is not None and self.longitude is not None:
            self.geocode_status = "found"
        # Always populate normalized fields
        self.norm_loc_name = normalize_text(self.loc_name)
        self.norm_city = normalize_text(self.city_name or "")
        self.norm_state = normalize_text(
            self.state_abbr.lower() if self.state_abbr else ""
        )
        self.norm_address = normalize_address(self.address or "")

        # Build fingerprint
        self.fingerprint = self.build_fingerprint()

        super().save(*args, **kwargs)

    class Meta:
        ordering = ['loc_name']  # sort by loc_name by default  
        
    def __str__(self):
        return f"{self.loc_name}"
    
    def can_edit(self, user):
        if not user.is_authenticated:
            return False
        if user.is_staff:
            return True
        if not self.org:
            return False
        return self.org.managed.filter(
            profile=user.profile
        ).exists()
    
    @property
    def state_abbr(self):
        return self.us_state.abbr if self.us_state_id else ""
    
    @property
    def organizations(self):
        orgs = {}

        for session in (
            Session.objects.current()
            .filter(location=self)
            .select_related("activity__org")
        ):
            org = session.activity.org

            if not org:
                continue

            # Exclude the owning org
            if self.org_id and org.id == self.org_id:
                continue

            orgs[org.id] = org

        return sorted(orgs.values(), key=lambda o: o.org_name)



class ActivityQuerySet(models.QuerySet):
    def base(self):
        return self.filter(
            deleted=False,
            org__deleted=False
        )
    
    def for_state(self, state):
        from .models import Organization
        return self.filter(
            org__in=Organization.objects.active().visible_in(state).values("pk")
        )
    
    def with_active_flag(self):
        current_sessions = Session.objects.current().filter(
            activity=OuterRef('pk')
        )

        return self.base().annotate(
            is_active=Exists(current_sessions)
        )
    def active(self):
        current_sessions = Session.objects.current().filter(
            activity=OuterRef('pk')
        )
        return self.base(
        ).annotate(
            has_current_session=Exists(current_sessions)
        ).filter(
            has_current_session=True
        )
    def volunteer(self):
        return self.active().filter(
            activity_type="v"
        )
    def training(self):
        return self.active().filter(
            activity_type="t"
        )
    def event(self):
        return self.active().filter(
            activity_type="e"
        )
    
class Activity(models.Model):
    org = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="activities")
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    activity_type = models.CharField(max_length=1,
                                  choices=[("v","Volunteer"),("t","Learn" ),("e","Event")])
    time_commitment = models.ForeignKey( Commitment, on_delete=models.SET_NULL, null=True, blank=True)
    time_commitment_txt = models.CharField(max_length=255, default="", blank=True, null=True)
    categories = models.ManyToManyField(EventCategory, blank=True, related_name="category_activities")
    date_description = models.CharField(max_length=255, default='', blank=True, null=True)
    time_description = models.CharField(max_length=255, default='', blank=True, null=True)
    expire_date = models.DateField(default=default_expire_date,    null=True,
    blank=True,)
    activity_url = models.URLField(max_length=255, default="", blank=True, null=True)
    
    has_cost = models.BooleanField(default=False)
    contact_email = models.EmailField(default="", blank=True, null=True)
    prerequisites = models.CharField(max_length=255, blank=True, null=True)
    owner = models.ForeignKey(Profile, on_delete=models.CASCADE, related_name='owned_acts', default="", null=True, blank=True)
    deleted = models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_by =models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name="created_activities")
    created_at =models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name="updated_activities")
    updated_at = models.DateTimeField(auto_now=True)
    source_upload = models.ForeignKey(ActivityUpload, null=True, blank=True, on_delete=SET_NULL)
    interest_count = models.PositiveIntegerField(default=0)
    objects = ActivityQuerySet().as_manager()       # default behavior
    all_objects = models.Manager()

    def __str__(self):
        return f"{self.title} ({self.org})"
    
    def can_edit(self, user):
        if not user.is_authenticated:
            return False
        return (
            user.is_staff
            or self.org.managed.filter(profile=user.profile).exists()
    )
    def save(self, *args, **kwargs):
        self.activity_url = normalize_url(self.activity_url)
       
        super().save(*args, **kwargs)
    @property
    def is_newly_added(self):
        return self.created_at >= timezone.now() - timedelta(days=15)
    @property
    def location_groups(self):
        """
        Groups sessions by physical location for display.

        Returns:
            [
                {
                    "location": <Location> | None,
                    "sessions": [Session, Session, ...],
                    "rowspan": int,
                },
                ...
            ]
        """

        sessions = sorted(
            self.sessions.all(),
            key=lambda s: (
                s.location.loc_name if s.location else "",
                s.start or timezone.datetime.max.replace(tzinfo=timezone.get_current_timezone()),
            ),
        )

        groups = []

        for location, rows in groupby(sessions, key=lambda s: s.location):
            rows = list(rows)
            groups.append({
                "location": location,
                "sessions": rows,
                "rowspan": len(rows),
            })

        return groups

class SessionQuerySet(models.QuerySet):
    def active(self):
        
        return self.filter(
            deleted=False,
            activity__deleted=False,
            activity__org__deleted=False
        )
    def current(self):
        today = timezone.now().date()

        return self.active().filter(
        # Ongoing activities
        Q(ongoing=True) & (
            Q(start__isnull=True) |
            Q(start__lte=today) &
            (Q(end__isnull=True) | Q(end__gte=today))
        )
        |
        # Dated activities
        Q(ongoing=False) & Q(start__gte=today)
    )
    def upcoming(self):
        return self.active().filter(ongoing=False )

    def ongoing(self):
        return self.active().filter(ongoing=True)
    
    def  for_state(self, state):
        from .models import Organization
        return self.filter(
            activity__org__in=Organization.objects.active().visible_in(state).values("pk")
        )
   
class Session(models.Model):
    activity=models.ForeignKey(Activity, on_delete=models.CASCADE, related_name="sessions")
    session_format = models.CharField(max_length=1 ,
                              choices=[("o","Online"),("i","InPerson" ),("b","Hybrid") , ("s","Self Selected Locations")])
    location = models.ForeignKey( Location, null=True, blank=True, on_delete=models.SET_NULL, related_name="sessions")
    session_url = models.URLField(max_length=255, default="", blank=True)
    ongoing = models.BooleanField(default=False)
    start = models.DateField(null=True, blank=True)
    end = models.DateField(null=True, blank=True)
    session_comment = models.CharField(max_length=100, blank=True, null=True)
    deleted=models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_by =models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name="created_sessions")
    created_at =models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name="updated_sessions")
    updated_at = models.DateTimeField(auto_now=True)
    source_upload = models.ForeignKey(ActivityUpload, null=True, blank=True, on_delete=SET_NULL)

    objects = SessionQuerySet.as_manager()
    all_objects = models.Manager()

    def clean(self):
        errors ={}
        if self.session_format =="i":
            if not self.location:
                errors["location"]="In-person sessions require a location."
        elif self.session_format =="o":
            if not self.session_url:
                errors["session_url"]="online sessions require a session URL."

        if errors:
            raise ValidationError(errors)
        
    def save(self, *args, **kwargs):
        if (self.session_format in ["i","b"] 
            and not self.location and self.activity_id 
            and self.activity.org and self.activity.org.default_location):
            self.location = self.activity.org.default_location
        self.session_url = normalize_url(self.session_url)    
        super().save(*args, **kwargs)
    

    def __str__(self):
        return f"{self.activity.title} – {self.start}"
  

class RawLoadData(models.Model):
    upload = models.ForeignKey(ActivityUpload, on_delete=models.CASCADE)
    row_number = models.IntegerField()
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, null=True, blank=True)

    # 🔹 RAW INPUT (exactly what came from CSV)
    raw_data = models.JSONField(null=True, blank=True)

    # 🔹 CLEANED / PARSED FIELDS (typed, nullable)
    title = models.CharField(max_length=255, null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    activity_type = models.CharField(max_length=50, null=True, blank=True)

    location_name = models.CharField(max_length=255, null=True, blank=True)
    address = models.CharField(max_length=255, null=True, blank=True)
    city = models.CharField(max_length=255, null=True, blank=True)
    
    state = models.CharField(max_length=2, null=True, blank=True)
    zip = models.CharField(max_length=20, null=True, blank=True)

    ongoing = models.BooleanField(null=True)   # ✅ changed

    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)  # ✅ FIXED (was CharField)

    time_commitment = models.CharField(max_length=255, null=True, blank=True)
    time_description = models.CharField(max_length=255, null=True, blank=True)
    date_description = models.CharField(max_length=255, null=True, blank=True)

    expire_date = models.DateField(null=True, blank=True)
    activity_url = models.CharField(max_length=255, null=True, blank=True)
    
    has_cost = models.BooleanField(null=True)   # ✅ changed
    session_format = models.CharField(max_length=10, null=True, blank=True)    # ✅ changed
    session_url = models.CharField(max_length=255, null=True, blank=True)

    contact_email = models.CharField(max_length=255, null=True, blank=True)
    prerequisites = models.CharField(max_length=255, blank=True, null=True)
    categories = models.CharField(max_length=255, null=True, blank=True)
    # 🔹 VALIDATION OUTPUT
    validation_errors = models.JSONField(default=dict)
    validation_warnings = models.JSONField(default=dict)

    # 🔹 PROCESSING STATUS
    status = models.CharField(
        max_length=50,
        default="pending"
        # pending, error, warning, valid, skipped, approved
    )

    def __str__(self):
        return f"Row {self.row_number} - {self.title or 'No Title'}"

class Pending_Location(models.Model):
    
    org = models.ForeignKey(Organization, on_delete=models.SET_NULL, blank=True, null=True, related_name="pending_locations")
    loc_name= models.CharField(max_length=255)
    physical_location = models.BooleanField(default=True)
    address = models.CharField(max_length=255, default ='', blank=True, null=True)
    city_name = models.CharField(max_length=255, blank=True,null=True )
    county_id = models.ForeignKey(County, blank=True, null=True, on_delete=models.SET_NULL)
    region=models.ForeignKey(Region, blank=True, null=True, on_delete=models.SET_NULL)
    us_state = models.ForeignKey("State", null=True, blank=True, on_delete=models.PROTECT, related_name="pending_locations")
    
    zip_code = models.CharField(max_length=20, blank=True)
    org_loc_url = models.URLField(max_length=255, default="", blank=True)
    location_about = models.TextField(default="", blank=True )
    contact_email = models.EmailField(default="", blank=True)
    
    created_by =models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, related_name="created_pending_locations")
    created_at =models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, related_name="updated_pending_locations"  )
    updated_at = models.DateTimeField(auto_now=True)
    source_upload = models.ForeignKey(ActivityUpload, on_delete=models.CASCADE)
    processing_status = models.CharField(max_length=50,
            choices=[
                ("match", "Matched existing location"),
                ("create", "Create new location"),
                ("merge", "Merge with selected location"),
                ("skip", "Skip"),
            ],
            default="create",)
        

    real_location = models.ForeignKey(
        Location, null=True, blank=True, on_delete=models.SET_NULL
    )  # points to production if this is a match

    match_score = models.IntegerField(default=0, blank=True)
    match_reason = models.CharField(max_length=255, blank=True)

     # 👇 MACHINE FIELDS
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    norm_loc_name = models.CharField(max_length=255, blank=True)
    norm_address = models.CharField(max_length=255, blank=True)
    norm_city = models.CharField(max_length=100, blank=True)
    norm_state = models.CharField(max_length=2, blank=True)

    fingerprint = models.CharField(max_length=500)

    @property
    def state_abbr(self):
        return self.us_state.abbr if self.us_state_id else ""
    
    def build_fingerprint(self):
        return build_location_fingerprint(
        
        loc_name=self.norm_loc_name,
        address=self.norm_address,
        city_name=self.norm_city,
        state=self.norm_state,
    )
    
    def save(self, *args, **kwargs):
        # 👇 ALWAYS populate normalized fields
        self.norm_loc_name = normalize_text(self.loc_name)
        self.norm_city = normalize_text(self.city_name)
        self.norm_state = normalize_text(self.state_abbr.lower() if self.state_abbr else "")
        self.norm_address = normalize_address(self.address)

        # 👇 build fingerprint
        self.fingerprint = self.build_fingerprint()

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.loc_name} ({self.org})"
    
    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source_upload", "fingerprint"],
                name="unique_pending_location_per_upload_fingerprint",
            )
        ]

    
class Pending_Activity(models.Model):
    org = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="pending_activities")
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    activity_type = models.CharField(max_length=1,
                                  choices=[("v","Volunteer Opportunity"),("t","Training" ),("e","Event")])
    time_commitment = models.ForeignKey( Commitment, on_delete=models.SET_NULL, null=True, blank=True)
    time_description = models.CharField(max_length=255, default='', blank=True, null=True)
    
    date_description = models.CharField(max_length=255, default='', blank=True, null=True)
    expire_date = models.DateField(default=default_expire_date)
    activity_url = models.URLField(max_length=255, default="", blank=True, null=True)
    has_cost = models.BooleanField(default=False)
    contact_email = models.EmailField(default="", blank=True, null=True)
    prerequisites = models.CharField(max_length=255, blank=True, null=True)
    created_by =models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name="created_pending_activities")
    created_at =models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name="updated_pending_activities")
    updated_at = models.DateTimeField(auto_now=True)
    source_upload = models.ForeignKey(ActivityUpload, on_delete=models.CASCADE)
    processing_status = models.CharField(max_length=50, default="pending")  # pending, approved, rejected
    categories =  models.ManyToManyField(EventCategory, blank=True, related_name="category_pending_activities")
    raw_category_text = models.CharField(max_length=255, null=True, blank=True)
    
    def __str__(self):
        return f"{self.title} ({self.org})"

class Pending_Session(models.Model):
    activity=models.ForeignKey(Pending_Activity, on_delete=models.CASCADE, related_name="pending_sessions")
    session_format = models.CharField(max_length=1 ,
                              choices=[("o","Online"),("i","InPerson" ),("b","Hybrid")])
    location = models.ForeignKey( Pending_Location, null=True, blank=True, on_delete=models.SET_NULL, related_name="pending_sessions")
    session_url = models.URLField(max_length=255, default="", blank=True, null=True)
    ongoing = models.BooleanField(default=False)
    start = models.DateField(null=True, blank=True)
    end = models.DateField(null=True, blank=True)
    deleted=models.BooleanField(default=False)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_by =models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name="created_pending_sessions")
    created_at =models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(Profile, on_delete=models.SET_NULL, null=True, blank=True, related_name="updated_pending_sessions"   )
    updated_at = models.DateTimeField(auto_now=True)
    processing_status = models.CharField(max_length=50, default="pending")  # pending, approved, rejected
    source_upload = models.ForeignKey(ActivityUpload, on_delete=models.CASCADE)

    def __str__(self):
        return f"{self.activity.title} – {self.start}"  
    
class Feedback(models.Model):
    name = models.CharField(max_length=100, blank=True)
    email = models.EmailField(blank=True)
    note = models.TextField()
    page_url = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    handled = models.BooleanField(default=False)
    state = models.ForeignKey("State", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    def __str__(self):
        who = self.name or self.email or "Anonymous"
        return f"{who} - {self.created_at:%Y-%m-%d %H:%M}"
    
    def save(self, *args, **kwargs):
        is_new = self.pk is None

        super().save(*args, **kwargs)

        if is_new:
            safe_send_mail(
                subject="New feedback received",
                message=(
                    f"New feedback was submitted.\n\n"
                    f"Name: {self.name or 'Not provided'}\n"
                    f"Email: {self.email or 'Not provided'}\n\n"
                    f"Page: {self.page_url or 'Not provided'}\n\n"
                    f"Message:\n{self.note}"
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=["mary@eckmeier.com"],
                category="admin",
                fail_silently=False,
            )




class ActivityLog(models.Model):
    ACTION_CHOICES = [
        ("calendar_view", "Calendar viewed"),
        ("map_view", "Map viewed"),
        ("org_list_view", "Organization list viewed"),
        ("activity_list_view", "Activity list viewed"),
        ("org_enroll", "Organization enrollment"),
        ("favorite_add", "Favorite added"),
        ("favorite_remove", "Favorite removed"),
        ("interest_click", "Interest click"),

        ("profile_update", "Profile update"),
        ("org_update", "Organization update"),
        ("activity_create", "Activity created"),
        ("activity_update", "Activity update"),
        ("location_create", "Location created"),
        ("location_update", "Location update"),
        ("upload_success", "Upload success"),
        ("upload_cancel", "Upload canceled"),
        ("upload_rollback", "Upload rolled back"),
        ("feedback", "Feedback submitted"),
    ]

    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=50, choices=ACTION_CHOICES)
    state = models.ForeignKey("State", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    org = models.ForeignKey( Organization, on_delete=models.SET_NULL, null=True, blank=True )
    location = models.ForeignKey( Location, on_delete=models.SET_NULL, null=True, blank=True )
    activity = models.ForeignKey( Activity, on_delete=models.SET_NULL, null=True, blank=True )

    path = models.CharField(max_length=500, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    session_key = models.CharField( max_length=40,    null=True,    blank=True,    db_index=True,)

    class Meta:
        indexes = [
            models.Index(fields=["action"]),
            models.Index(fields=["created_at"]),
            models.Index(fields=["org"]),
            models.Index(fields=["location"]),
        ]

    def __str__(self):
        return f"{self.action} - {self.created_at:%Y-%m-%d %H:%M}"

class EmailLog(models.Model):
    sent_at = models.DateTimeField(auto_now_add=True)
    category = models.CharField(max_length=50)
    recipient = models.EmailField()
    subject = models.CharField(max_length=255)
    status = models.CharField(
    max_length=30,
    choices=[
        ("SENT", "Sent"),
        ("BLOCKED_HOURLY", "Blocked Hourly"),
        ("BLOCKED_MONTHLY", "Blocked Monthly"),
        ("DISABLED", "Email Disabled"),
        ("FAILED", "Send Failed"),
        ("PENDING", "Pending"),
    ],
    default="SENT",
)
class Video(models.Model):
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    audience = models.CharField(max_length=255, default="", blank=True, null=True)
    video_url = models.URLField(max_length=255, default="", blank=True, null=True)
    video_id = models.CharField(max_length=255, default="", blank=True, null=True)
    estimated_time = models.CharField(max_length=255, default="", blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.title