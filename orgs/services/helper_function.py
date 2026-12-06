from datetime import date, timedelta
import os
import re
from difflib import SequenceMatcher
import boto3
import json
from botocore.config import Config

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

def normalize_text(val):
    if not val:
        return ""
    val = val.lower().strip()
    
    val = re.sub(r"\s+", " ", val)
    return (val or "").strip().lower()
 

def normalize_for_matching(val):
    """
    Normalize text for approximate matching.
    Removes punctuation and standardizes whitespace.
    """

    if not val:
        return ""

    val = str(val).lower().strip()

    # Replace punctuation and special characters with spaces
    val = re.sub(r"[^a-z0-9\s]", " ", val)

    # Collapse multiple spaces
    val = re.sub(r"\s+", " ", val)

    return val.strip()   

def normalize_address(addr):
    if not addr:
        return ""

    addr = addr.lower().strip()
    addr = re.sub(r"[.,]", "", addr)

    for k, v in ADDRESS_MAP.items():
        addr = addr.replace(k, v)

    # remove unit info
    addr = re.sub(r"(apt|suite|ste|#)\s*\w+", "", addr)

    addr = re.sub(r"\s+", " ", addr)
   
    return (addr or "").strip().lower()

def default_expire_date():
    return date.today() + timedelta(days=365)

def normalize_url(url):
        if url:
            url = url.strip()
            if not url.startswith(("http://", "https://")):
                return "https://" + url
        return url

def build_location_fingerprint(*,  loc_name, address=None, city_name=None, state=None):
    name = normalize_text(loc_name)
    address = normalize_address(address)
    city = normalize_text(city_name)
    state = normalize_text(state)

    if address:
        return f"addr|{name}|{address}|{city}|{state}"

    return f"{name}|{city}|{state}"

def normalize_zip_code(value):
    """
    Convert raw zip input into a clean 5-digit ZIP string.
    Returns None if the value cannot be normalized.
    """

    if value is None:
        return None

    value = str(value).strip()

    if not value:
        return None

    # Handle Excel/pandas-style values like 53217.0
    if value.endswith(".0"):
        value = value[:-2]

    # Handle ZIP+4
    if "-" in value:
        value = value.split("-")[0].strip()

    # Keep only digits
    value = "".join(ch for ch in value if ch.isdigit())

    if not value:
        return None

    # Pad leading zero ZIPs if needed
    if len(value) < 5:
        value = value.zfill(5)

    # Use only the first 5 digits
    value = value[:5]

    if len(value) != 5:
        return None

    return value

def get_county_from_zip(zip_code, state):
    from orgs.models import ZipToCounty

    zip_code = normalize_zip_code(zip_code)
    if not zip_code or state is None:
        return None

    zip_row = (
        ZipToCounty.objects
        .select_related("county__region")
        .filter(zip=zip_code, state=state)
        .first()
    )
    return zip_row.county if zip_row else None

def normalize_county(value):
    """Remove the word county for comparisons."""

    value = normalize_for_matching(value)

    value = re.sub(r"\bcounty\b", "", value)

    return value.strip()

def normalize_location_name(name):
    if not name:
        return ""

    name = name.lower().strip()

    replacements = {
        "&": "and",
        " ctr": " center",
        " ctr.": " center",
        " natl": " national",
        " natl.": " national",
        " nature ctr": " nature center",
        " inc": "",
        " inc.": "",
        ",": "",
        ".": "",
        "-": " ",
    }

    for old, new in replacements.items():
        name = name.replace(old, new)

    return " ".join(name.split())


def similarity(a, b):
    return SequenceMatcher(
        None,
        normalize_location_name(a),
        normalize_location_name(b)
    ).ratio()

def normalize_address_key(loc):
    parts = [
        loc.address,
        loc.city_name,
        loc.state_abbr,
        loc.zip_code,
    ]

    return "|".join(
        str(part).lower().strip()
        for part in parts
        if part
    )

def get_backup_status(environment):
    """
    Retrieve backup status JSON from Cloudflare R2.
    """
    endpoint = os.environ.get(
        "R2_ENDPOINT_URL",
        f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
    )

    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
        config=Config(
            retries={"max_attempts": 3, "mode": "standard"},
            connect_timeout=15,
            read_timeout=60,
        ),
    )

    key = f"database-backups/{environment}/backup-status.json"

    try:
        response = client.get_object(
            Bucket=os.environ["R2_BUCKET_NAME"],
            Key=key,
        )
        return json.loads(response["Body"].read().decode("utf-8"))

    except Exception:
        return None