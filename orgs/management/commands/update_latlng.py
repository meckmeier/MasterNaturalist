from django.utils import timezone
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from geopy.geocoders import Nominatim
from geopy.extra.rate_limiter import RateLimiter
from django.utils import timezone

import re

from geopy.exc import (
    GeocoderRateLimited,
    GeocoderServiceError,
    GeocoderTimedOut,
    GeocoderUnavailable,
)

import logging

from orgs.models import Location


logger = logging.getLogger(__name__)

def normalize(value):
    """Ignore capitalization and punctuation when comparing names."""
    value = (value or "").lower().strip()
    value = re.sub(r"[^a-z0-9\s]", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def normalize_address(value):
    """Standardize common street suffixes for address comparisons."""
    value = normalize(value)
    replacements = {
        "street": "st",
        "road": "rd",
        "avenue": "ave",
        "drive": "dr",
        "lane": "ln",
        "boulevard": "blvd",
        "court": "ct",
    }
    return " ".join(replacements.get(word, word) for word in value.split())


def candidate_name(candidate):
    raw = getattr(candidate, "raw", {}) or {}
    return raw.get("name") or (raw.get("namedetails") or {}).get("name") or ""


def candidate_street_address(candidate):
    raw = getattr(candidate, "raw", {}) or {}
    address = raw.get("address") or {}
    house_number = address.get("house_number", "")
    road = (
        address.get("road")
        or address.get("pedestrian")
        or address.get("residential")
        or address.get("footway")
        or ""
    )
    return " ".join(part for part in (house_number, road) if part).strip()


# Results at this level are too broad to be useful as a
# location for an activity.
BROAD_TYPES = {
    "country",
    "state",
    "county",
    "city",
    "town",
    "village",
    "municipality",
    "postcode",
}


class Command(BaseCommand):
    help = "Find coordinates for Location records."
    def add_arguments(self, parser):

        parser.add_argument(
            "--all",
            action="store_true",
            help="Process all locations, including those that already have coordinates.",
        )

        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Replace existing coordinates (requires --all).",
        )

        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Only process this many locations.",
        )

        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show results without saving coordinates.",
        )

    def handle(self, *args, **options):

        update_all = options["all"]
        overwrite = options["overwrite"]
        limit = options["limit"]
        dry_run = options["dry_run"]

        if overwrite and not update_all:
            raise CommandError("--overwrite requires --all.")

        # ---------------------------------------------------------
        # Nominatim
        # ---------------------------------------------------------

        geolocator = Nominatim(
            user_agent="WildPathsWI/1.0 (contact: mary@eckmeier.com)",
            timeout=10,
        )

        geocode = RateLimiter(
            geolocator.geocode,
            min_delay_seconds=2,
            max_retries=0,
            swallow_exceptions=False,
        )

        # ---------------------------------------------------------
        # Locations to process
        # ---------------------------------------------------------

        if update_all:
            locations = Location.objects.all()
        else:
            locations = Location.objects.filter(
                 Q(latitude__isnull=True)
                    | Q(longitude__isnull=True),
                geocode_status="pending",
                )
            

        locations = locations.order_by("id")

        if limit:
            locations = locations[:limit]

        total = locations.count()

        self.stdout.write(
            f"Processing {total} location(s)..."
        )

        found = 0
        manual_review = 0
        skipped = 0

        # ---------------------------------------------------------
        # Process locations
        # ---------------------------------------------------------

        for loc in locations:

            name = (loc.loc_name or "").strip()
            address = (loc.address or "").strip()
            city = (loc.city_name or "").strip()
            state = (loc.us_state.name or "").strip()
            county = (loc.county_id.county_name or "").strip() if loc.county_id else ""
            zip_code = (loc.zip_code or "").strip()

            self.stdout.write("")
            self.stdout.write("=" * 50)
            self.stdout.write(f"Location {loc.id}: {name}")

            # Need a name or address to search
            if not name and not address:
                self.stdout.write(
                    self.style.WARNING("  No name or address. Skipping.")
                )
                skipped += 1
                continue

            accepted = None
            accepted_method = None
            accepted_query = None
            had_results = False
            search_error = False

            # ---------------------------------------------------------
            # NAME SEARCH
            # ---------------------------------------------------------

            if name:

                if county:
                    query = f"{name}, {county} County, {state}, USA"
                else:
                    query = f"{name}, {state}, USA"

                self.stdout.write("  Trying name search:")
                self.stdout.write(f"    {query}")

                logger.info(
                    "GEOCODE NAME | loc_id=%s | query=%r",
                    loc.id,
                    query,
                )

                try:
                    candidates = geocode(
                        query,
                        exactly_one=False,
                        limit=5,
                        namedetails=True,
                    )

                    if not candidates:
                        self.stdout.write("  No name results.")

                    else:
                        had_results = True
                        self.stdout.write(
                            f"  Found {len(candidates)} candidate(s)."
                        )

                        matching_candidates = []

                        for candidate in candidates:
                            raw = getattr(candidate, "raw", {}) or {}
                            result_class = raw.get("class")
                            result_type = raw.get("type")
                            display_name = raw.get("display_name", "")
                            returned_name = candidate_name(candidate)

                            self.stdout.write(f"    Candidate: {display_name}")
                            self.stdout.write(
                                f"      Type: {result_class}/{result_type}"
                            )

                            if result_type in BROAD_TYPES:
                                continue

                            # Require the returned place name to match the
                            # stored name (ignoring punctuation/case). If it
                            # does not, let the address search try instead.
                            if normalize(name) == normalize(returned_name):
                                matching_candidates.append(candidate)

                        if len(matching_candidates) == 1:
                            accepted = matching_candidates[0]
                            accepted_method = "name"
                            accepted_query = query
                            self.stdout.write(
                                self.style.SUCCESS("  One name match accepted.")
                            )
                        elif len(matching_candidates) > 1:
                            self.stdout.write(
                                self.style.WARNING(
                                    "  Multiple name matches; trying address."
                                )
                            )
                        else:
                            self.stdout.write(
                                self.style.WARNING(
                                    "  No matching name result; trying address."
                                )
                            )

                except GeocoderRateLimited:

                    search_error = True
                    self.stdout.write(
                        self.style.ERROR(
                            "  Nominatim rate limit reached. Stopping."
                        )
                    )

                    if not dry_run:
                        loc.geocode_status = "pending"
                        loc.geocode_checked_at = timezone.now()
                        loc.save(update_fields=["geocode_status", "geocode_checked_at"])
                    manual_review += 1
                    break

                except (
                    GeocoderTimedOut,
                    GeocoderServiceError,
                    GeocoderUnavailable,
                ) as e:

                    search_error = True
                    self.stdout.write(
                        self.style.ERROR(
                            f"  Geocoder error: {type(e).__name__}"
                        )
                    )

                    logger.warning(
                        "GEOCODE NAME ERROR | loc_id=%s | error=%s",
                        loc.id,
                        e,
                    )

            # =====================================================
            # 2. ADDRESS SEARCH
            #
            # Address + city + state + ZIP.
            #
            # NO COUNTY CHECK.
            #
            # The address is considered authoritative even if
            # its county differs from the stored county.
            # =====================================================

            if accepted is None and address:

                address_parts = [address]

                if city:
                    address_parts.append(city)

                address_parts.append(state)

                if zip_code:
                    address_parts.append(zip_code)

                address_parts.append("USA")

                query = ", ".join(address_parts)

                self.stdout.write(
                    "  Trying address search:"
                )
                self.stdout.write(
                    f"    {query}"
                )

                logger.info(
                    "GEOCODE ADDRESS | loc_id=%s | query=%r",
                    loc.id,
                    query,
                )

                try:

                    candidates = geocode(
                        query, exactly_one=False, limit=5, addressdetails=True
                    )

                    if not candidates:

                        self.stdout.write(
                            "  No address result."
                        )

                    else:
                        had_results = True
                        usable_candidates = []

                        for candidate in candidates:
                            raw = getattr(candidate, "raw", {}) or {}
                            result_class = raw.get("class")
                            result_type = raw.get("type")
                            display_name = raw.get("display_name", "")

                            self.stdout.write(f"    Candidate: {display_name}")
                            self.stdout.write(
                                f"      Type: {result_class}/{result_type}"
                            )

                            if result_type not in BROAD_TYPES:
                                usable_candidates.append(candidate)

                        if len(usable_candidates) == 1:
                            accepted = usable_candidates[0]
                        elif len(usable_candidates) > 1:
                            # When Nominatim returns several address results,
                            # use the street portion to identify one clear match.
                            address_matches = [
                                candidate
                                for candidate in usable_candidates
                                if candidate_street_address(candidate)
                                and normalize_address(address)
                                == normalize_address(candidate_street_address(candidate))
                            ]
                            if len(address_matches) == 1:
                                accepted = address_matches[0]

                        if accepted:
                            accepted_method = "address"
                            accepted_query = query
                            self.stdout.write(
                                self.style.SUCCESS("  Address result accepted.")
                            )
                        else:
                            self.stdout.write(
                                self.style.WARNING(
                                    "  Address results were ambiguous or too broad."
                                )
                            )

                except GeocoderRateLimited:

                    search_error = True
                    self.stdout.write(
                        self.style.ERROR(
                            "  Nominatim rate limit reached. "
                            "Stopping."
                        )
                    )

                    if not dry_run:
                        loc.geocode_status = "pending"
                        loc.geocode_checked_at = timezone.now()
                        loc.save(update_fields=["geocode_status", "geocode_checked_at"])
                    manual_review += 1
                    break

                except (
                    GeocoderTimedOut,
                    GeocoderServiceError,
                    GeocoderUnavailable,
                ) as e:

                    search_error = True
                    self.stdout.write(
                        self.style.ERROR(
                            f"  Geocoder error: "
                            f"{type(e).__name__}"
                        )
                    )

                    logger.warning(
                        "GEOCODE ADDRESS ERROR | "
                        "loc_id=%s | error=%s",
                        loc.id,
                        e,
                    )

            # =====================================================
            # 3. SAVE RESULT OR RECORD STATUS
            # =====================================================

            checked_at = timezone.now()

            if accepted:
                self.stdout.write(
                    self.style.SUCCESS(
                        f"FOUND: {name}\n"
                        f"  Method:  {accepted_method}\n"
                        f"  Query:   {accepted_query}\n"
                        f"  Match:   {accepted.address}\n"
                        f"  Coords:  {accepted.latitude}, {accepted.longitude}"
                    )
                )

                if not dry_run:
                    # Preserve any coordinate already present unless --overwrite
                    # was explicitly supplied with --all.
                    if overwrite or loc.latitude is None:
                        loc.latitude = accepted.latitude
                    if overwrite or loc.longitude is None:
                        loc.longitude = accepted.longitude

                    loc.geocode_status = "found"
                    loc.geocode_checked_at = checked_at
                    
                    loc.save(
                        update_fields=[
                            "latitude",
                            "longitude",
                            "geocode_status",
                            "geocode_checked_at",
                        ]
                    )

                else:
                    self.stdout.write("  Dry run: no changes saved.")

                found += 1

            else:
                if search_error:
                    status = "pending"
                    message = "Search error; status left pending for another attempt."
                elif had_results:
                    status = "review"
                    message = "Results found, but no single reliable match."
                else:
                    status = "not_found"
                    message = "No usable results found."

                self.stdout.write(
                    self.style.WARNING(f"NO USABLE MATCH: {name}")
                )
                self.stdout.write(f"  --> {message}")

                logger.warning(
                    "GEOCODE %s | loc_id=%s | loc_name=%r",
                    status.upper(),
                    loc.id,
                    name,
                )

                if not dry_run:
                    loc.geocode_status = status
                    loc.geocode_checked_at = checked_at
                    loc.save(
                        update_fields=["geocode_status", "geocode_checked_at"]
                    )

                if status == "review":
                    manual_review += 1
                elif status == "not_found":
                    skipped += 1

        # ---------------------------------------------------------
        # Summary
        # ---------------------------------------------------------

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"Done. Found: {found}, "
                f"Manual review: {manual_review}, "
                f"Skipped: {skipped}"
            )
        )