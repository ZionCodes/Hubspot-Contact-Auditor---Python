import os
import time
import requests
import gspread
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from collections import defaultdict
from datetime import datetime

load_dotenv(dotenv_path=".env")


API_KEY                 = os.getenv("HUBSPOT_SERVICE_KEY")
GOOGLE_SHEET_NAME       = "HubSpot Contact Audit"
GOOGLE_CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
HUBSPOT_BASE_URL        = "https://api.hubapi.com"

FIELD_WEIGHTS = {
    "email":    40,
    "company":  20,
    "jobtitle": 20,
    "phone":    20,
}

PROPERTIES_TO_FETCH = ["email", "firstname", "lastname", "company", "jobtitle", "phone"]

DUPLICATE_YES = "true"  
DUPLICATE_NO  = "false"   


def get_headers():
    return {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json"
    }


# ─── FETCH ────────────────────────────────────────────────────────────────────

def get_all_contacts():
    contacts = []
    url = f"{HUBSPOT_BASE_URL}/crm/v3/objects/contacts"
    params = {
        "limit": 100,
        "properties": ",".join(PROPERTIES_TO_FETCH),
    }

    page = 1
    while True:
        print(f"  Fetching page {page}...")
        res = requests.get(url, headers=get_headers(), params=params)

        if res.status_code != 200:
            print(f"❌ Error {res.status_code}: {res.text}")
            break

        data = res.json()
        contacts.extend(data.get("results", []))

        after = data.get("paging", {}).get("next", {}).get("after")
        if after:
            params["after"] = after
            page += 1
            time.sleep(0.1)
        else:
            break

    print(f"✅ Fetched {len(contacts)} contacts")
    return contacts


# ─── SCORING ──────────────────────────────────────────────────────────────────

def calculate_score(properties):
    """Score out of 100 based on FIELD_WEIGHTS."""
    return sum(
        weight for field, weight in FIELD_WEIGHTS.items()
        if properties.get(field) and str(properties[field]).strip()
    )


def get_missing_fields(properties):
    """Return list of fields with no value."""
    return [
        field for field in FIELD_WEIGHTS
        if not properties.get(field) or not str(properties[field]).strip()
    ]


# ─── DUPLICATE DETECTION ──────────────────────────────────────────────────────

def detect_duplicates(contacts):
    """
    Flag contacts as potential duplicates if they share
    the same email domain and the same first name.
    Returns a set of contact IDs.
    """
    domain_groups = defaultdict(list)

    for contact in contacts:
        email = contact.get("properties", {}).get("email", "")
        if email and "@" in email:
            domain = email.split("@")[1].lower().strip()
            domain_groups[domain].append(contact)

    duplicate_ids = set()

    for group in domain_groups.values():
        if len(group) < 2:
            continue
        seen = {}
        for contact in group:
            firstname = (contact.get("properties", {}).get("firstname") or "").lower().strip()
            cid = contact.get("id")
            if not firstname:
                continue
            if firstname in seen:
                duplicate_ids.add(cid)
                duplicate_ids.add(seen[firstname])
            else:
                seen[firstname] = cid

    return duplicate_ids


# ─── HUBSPOT WRITEBACK ────────────────────────────────────────────────────────

def update_contact_hubspot(contact_id, score, missing_fields, is_duplicate):
    """Patch audit results back onto the HubSpot contact record."""
    url = f"{HUBSPOT_BASE_URL}/crm/v3/objects/contacts/{contact_id}"
    payload = {
        "properties": {
            "data_quality_score": score,  # send as number not string
            "missing_fields": ", ".join(missing_fields) if missing_fields else "None",
            "potential_duplicate": DUPLICATE_YES if is_duplicate else DUPLICATE_NO,
        }
    }
    res = requests.patch(url, headers=get_headers(), json=payload)
    if res.status_code not in [200, 204]:
        # Print full error so we can see exactly what HubSpot rejected
        print(f"  ⚠️ Failed to update {contact_id}: {res.status_code}")
        print(f"     {res.text}")
    time.sleep(0.05)


# ─── DEBUG: CHECK PROPERTY OPTIONS ───────────────────────────────────────────

def debug_check_property_options():
    """Fetch and print the internal option values for potential_duplicate."""
    url = f"{HUBSPOT_BASE_URL}/crm/v3/properties/contacts/potential_duplicate"
    res = requests.get(url, headers=get_headers())
    if res.status_code == 200:
        data = res.json()
        options = data.get("options", [])
        print("\n── potential_duplicate option values ──")
        for opt in options:
            print(f"  Label: {opt.get('label')}  |  Internal value: {opt.get('value')}")
        print("────────────────────────────────────────\n")
    else:
        print(f"❌ Could not fetch property: {res.status_code} {res.text}")


# ─── GOOGLE SHEETS ────────────────────────────────────────────────────────────

def get_google_sheet():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]
    creds = Credentials.from_service_account_file(GOOGLE_CREDENTIALS_FILE, scopes=scopes)
    client = gspread.authorize(creds)
    try:
        spreadsheet = client.open(GOOGLE_SHEET_NAME)
        sheet = spreadsheet.get_worksheet(0)
        return sheet
    except gspread.exceptions.SpreadsheetNotFound:
        print(f"❌ Sheet '{GOOGLE_SHEET_NAME}' not found.")
        print("  Check the name matches exactly and is shared with the service account email.")
        return None


def write_report_to_sheet(sheet, rows, summary):
    sheet.clear()
    sheet.append_row([
        "Contact ID", "First Name", "Last Name", "Email", "Company",
        "Job Title", "Phone", "Score (/100)", "Missing Fields",
        "Potential Duplicate", "HubSpot URL", "Audited At"
    ])
    for row in rows:
        sheet.append_row(row)

    sheet.append_row([])
    sheet.append_row(["── SUMMARY ──"])
    sheet.append_row(["Total Contacts",           summary["total"]])
    sheet.append_row(["Fully Complete (100/100)", summary["complete"]])
    sheet.append_row(["Incomplete Records",        summary["total"] - summary["complete"]])
    sheet.append_row(["Potential Duplicates",      summary["duplicates"]])
    sheet.append_row(["Average Score",             f"{summary['avg_score']}/100"])
    sheet.append_row(["Audited At",                summary["audited_at"]])

    print(f"✅ Report written to: {GOOGLE_SHEET_NAME}")


# ─── MAIN ─────────────────────────────────────────────────────────────────────

def main():
    print("\n🚀 Starting HubSpot Contact Audit...\n")

    if not API_KEY:
        print("❌ HUBSPOT_SERVICE_KEY not found in .env")
        return

    print(f"✅ Token loaded: {API_KEY[:10]}...")
    audited_at = datetime.now().strftime("%Y-%m-%d %H:%M")

    print("\n📥 Fetching contacts...")
    contacts = get_all_contacts()
    if not contacts:
        print("❌ No contacts found.")
        return

    print("\n🔍 Detecting duplicates...")
    duplicate_ids = detect_duplicates(contacts)
    print(f"  {len(duplicate_ids)} contacts flagged")

    print("\n📊 Scoring and updating HubSpot...")
    rows = []
    total_score = 0
    complete_count = 0

    for i, contact in enumerate(contacts):
        cid   = contact.get("id")
        props = contact.get("properties", {})

        score        = calculate_score(props)
        missing      = get_missing_fields(props)
        is_duplicate = cid in duplicate_ids

        total_score += score
        if score == 100:
            complete_count += 1

        rows.append([
            cid,
            props.get("firstname", "") or "",
            props.get("lastname",  "") or "",
            props.get("email",     "") or "",
            props.get("company",   "") or "",
            props.get("jobtitle",  "") or "",
            props.get("phone",     "") or "",
            score,
            ", ".join(missing) if missing else "None",
            "Yes" if is_duplicate else "No",
            f"https://app.hubspot.com/contacts/record/0-1/{cid}",
            audited_at,
        ])

        update_contact_hubspot(cid, score, missing, is_duplicate)

        if (i + 1) % 10 == 0:
            print(f"  {i + 1}/{len(contacts)} processed...")

    rows.sort(key=lambda x: x[7])

    avg_score = round(total_score / len(contacts), 1) if contacts else 0
    summary = {
        "total":      len(contacts),
        "complete":   complete_count,
        "duplicates": len(duplicate_ids),
        "avg_score":  avg_score,
        "audited_at": audited_at,
    }

    print("\n📝 Writing to Google Sheets...")
    sheet = get_google_sheet()
    if sheet:
        try:
            write_report_to_sheet(sheet, rows, summary)
        except Exception as e:
            print(f"⚠️ Google Sheets write error: {e}")
    else:
        print("⚠️ Skipping Google Sheets output.")

    print("\n── Audit Complete ─────────────────────────")
    print(f"  Total:       {summary['total']}")
    print(f"  Complete:    {summary['complete']}")
    print(f"  Incomplete:  {summary['total'] - summary['complete']}")
    print(f"  Duplicates:  {summary['duplicates']}")
    print(f"  Avg score:   {summary['avg_score']}/100")
    print("───────────────────────────────────────────\n")


if __name__ == "__main__":
    main()