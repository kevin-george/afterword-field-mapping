"""Parse 'Vital json example.docx' (concatenated JSON objects) into schema/fields.json."""
import json
import sys
from pathlib import Path

from docx import Document

SRC = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.home() / "Downloads/afterword/Vital json example.docx"
OUT = Path(__file__).parent / "schema" / "fields.json"


def docx_text(path):
    doc = Document(str(path))
    return "\n".join(p.text for p in doc.paragraphs)


def split_objects(text):
    dec = json.JSONDecoder()
    idx, objs = 0, []
    while idx < len(text):
        while idx < len(text) and text[idx] in " \n\t\r ﻿":
            idx += 1
        if idx >= len(text):
            break
        obj, idx = dec.raw_decode(text, idx)
        objs.append(obj)
    return objs


# The source export leaves ~half the fields without a label. Derive a readable one from the field name so the
# model (and the UI) know what e.g. `pickup_addressCity` means. Derived labels are flagged label_derived=true.
OVERRIDES = {
    "sex": "Sex / Gender", "demogRace": "Race", "ssn": "Social Security number", "nameNick": "Nickname / also known as",
    "birthDate": "Date of birth", "age": "Age (years)", "ageMonths": "Age (months, if under 1 year)",
    "ageDays": "Age (days, if under 1 month)", "dateOfDeath": "Date of death", "weightEstimate": "Estimated weight",
    "whereAreThey": "Place of death (type of location)", "hasAutopsyPerformed": "Was an autopsy performed?",
    "addressIsWithinLimits": "Residence inside city limits?", "usArmedForces": "Ever in US Armed Forces?",
    "highestEducation": "Highest education", "dateOfDisposition": "Date of disposition",
    "disposition": "Method of disposition (burial, cremation...)", "caseNumber": "Case number",
    "spouse_sameAsMain": "Spouse is the same person as the main contact?", "main_relationship": "Main contact's relationship to the decedent",
    "main_cellPhone": "Main contact's phone", "main_email": "Main contact's email",
}
PREFIX = {
    "main": "Main contact (informant)", "pickup": "Place of death / pickup location", "spouse": "Spouse",
    "birth": "Place of birth", "crematory": "Crematory", "cemetery": "Cemetery", "fathers": "Father",
    "mothers": "Mother", "military": "Military",
}
PART = {"Street2": "apt / unit", "Zip": "ZIP code", "Name": "name"}


def derive_label(name):
    if name in OVERRIDES:
        return OVERRIDES[name]
    prefix, _, rest = name.partition("_")
    if not rest:
        for p in ("fathers", "mothers", "military"):  # fathersNameFirst, militaryBranch...
            if name.startswith(p):
                prefix, rest = p, name[len(p):]
                break
        else:
            prefix, rest = "", name
    words = "".join(" " + ch if ch.isupper() and k and (rest[k - 1].islower() or rest[k - 1].isdigit()) else ch
                    for k, ch in enumerate(rest)).lower().split()  # camelCase -> words
    words = [PART.get(w.title(), w) for w in words]
    if rest.startswith("address"):
        words = ["address"] + words[1:] if len(words) > 1 else words
    label = " ".join(words)
    who = PREFIX.get(prefix, "Decedent's" if rest.startswith("address") else "")
    return (f"{who}: {label}" if who else label).replace("Decedent's: ", "Decedent's residence ").strip().capitalize()


def main():
    # Word may convert straight quotes to curly ones; normalise before parsing.
    text = docx_text(SRC)
    text = text.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    objs = split_objects(text)
    fields = []
    for obj in objs:
        for card in obj.get("cards", []):
            section = card.get("title") or card.get("label") or card.get("name") or card.get("id") or ""
            for f in card.get("fields", []):
                name = f.get("name")
                if not name or name.startswith("_header"):
                    continue
                label = f.get("label") or f.get("labelOverride") or ""
                entry = {
                    "name": name,
                    "type": f.get("type") or "text",
                    "label": label or derive_label(name),
                    "section": section,
                }
                if not label:
                    entry["label_derived"] = True
                choices = f.get("choices")
                if isinstance(choices, list) and choices:
                    entry["choices"] = [str(c) for c in choices]
                fields.append(entry)
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(fields, indent=2))
    print(f"{len(objs)} objects, {len(fields)} fields -> {OUT}")


if __name__ == "__main__":
    main()
