
from pathlib import Path

import geopandas as gpd
from shapely import force_2d

from django.core.management.base import BaseCommand, CommandError


STATE_ABBRS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL",
    "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA",
    "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE",
    "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK",
    "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT",
    "VA", "WA", "WV", "WI", "WY",
}


class Command(BaseCommand):
    help = "Generate county GeoJSON files for all 50 states."

    def add_arguments(self, parser):
        parser.add_argument(
            "--source",
            required=True,
            help="Path to the national Census GeoPackage."
        )

    def handle(self, *args, **options):
        source = Path(options["source"])

        if not source.exists():
            raise CommandError(f"Source file not found: {source}")

        output_dir = (
            Path(__file__).resolve().parents[2]
            / "static"
            / "orgs"
            / "geo"
        )
        output_dir.mkdir(parents=True, exist_ok=True)

        self.stdout.write("Reading national county boundaries...")

        try:
            counties = gpd.read_file(
                source,
                layer="cb_2025_us_county_500k",
            )
        except Exception as exc:
            raise CommandError(f"Could not read GeoPackage: {exc}")

        # Keep only the 50 states.
        counties = counties[
            counties["STUSPS"].isin(STATE_ABBRS)
        ].copy()

        # Keep identifiers as strings, preserving leading zeros.
        counties["GEOID"] = (
            counties["GEOID"].astype(str).str.zfill(5)
        )

        # Leaflet uses ordinary 2D geographic coordinates.
        counties = counties.to_crs("EPSG:4326")
        counties.geometry = counties.geometry.map(force_2d)

        # Keep only the fields needed by WildPaths.
        counties = counties[
            ["GEOID", "NAME", "STUSPS", "STATE_NAME", "geometry"]
        ]

        total_files = 0

        for state_abbr, state_counties in counties.groupby("STUSPS"):
            state_abbr = state_abbr.lower()

            output_file = (
                output_dir / f"{state_abbr}_counties.geojson"
            )

            state_counties.to_file(
                output_file,
                driver="GeoJSON",
                index=False,
            )

            self.stdout.write(
                self.style.SUCCESS(
                    f"Created {output_file.name}: "
                    f"{len(state_counties)} counties"
                )
            )

            total_files += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"\nFinished! Generated {total_files} state files "
                f"in {output_dir}"
            )
        )
