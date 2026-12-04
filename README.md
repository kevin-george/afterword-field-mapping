# Afterword field-mapping demo (local, Ollama)

Run: `./run.sh`, then open http://localhost:8000. Share over the internet with `./share.sh` (Cloudflare quick tunnel + password; the URL changes each start).

Two modes (selector in the header):

1. **Read completed forms.** Upload filled PDF/DOCX files for one person; the right pane shows every Afterword
   field, editable and grouped by section. Fillable PDFs are read from their form fields (text, radio, checkbox, dropdown),
   so values are copied from the file, never generated. A second model cross-checks the result.
2. **Set up a blank form.** Upload a blank fillable PDF; get a document `fieldMapping` keyed by the PDF's
   own field names (`type`, `value: "vital.<property>"`, `valueMapper`, `fn:ifThen`/`fn:ifArrayHasValue`, signatures,
   auto-stamped dates). The model only picks the Afterword property per field; everything else is built by fixed rules
   (`template.py`). Change any property in the table, then Download. Review notes list anything needing a human look.
   Rules (from Afterword's examples, Dec 2026): yes/no and option checkboxes use `fn:ifThenV2|vital.x=Value,Yes,No`
   (`TRUTHY` for booleans; multi-selects keep `fn:ifArrayHasValue`). Repeated family signature blocks become
   `nok`, `nok2`, `nok3` (extra signers get `removeIf: context.nokN.name=NULL`) and the name/address/relationship boxes
   under each extra signer read `context.nokN.*`; the first signer's details read `Roles.nok.*` (York, Dec 4: preferred
   over the Main Contact `vital.main_*`; state vital records keep `vital.main_*`). Notary signatures are left blank;
   small "initial" boxes become `initials`. Unmatched boxes are a blank `string` on every form (York: Afterword fills
   them by hand) and are listed in one review note; unmatched Yes/No radios on authorization forms become `userChoice`.
   Split boxes (2-3 abutting boxes under one label): SSN -> `fn:ssnParts|ssn,1..3`, phone -> `fn:phoneParts|main_cellPhone,1..3`,
   DOB -> `date` with format `mm`/`dd`/`yyyy` (argument style and date formats unconfirmed by Afterword). A whole-name box
   given one name part (e.g. fathersNameFirst) is upgraded to that person's full name. A signature with no label is the
   family's when no other signature on the form is. `Roles.nok` carries name, email, phone, address, fullAddress,
   relationship (alias schema "nok"); city/state/zip boxes keep `vital.main_*`.

Files: `app.py` (server, fill mode), `template.py` (template mode), `formread.py` (fillable-PDF reader), `build_schema.py`
(`schema/fields.json` from the Afterword JSON export), `schema/vital-field-aliases.schema.json` (Afterword's full
list of 611 vital properties; the backbone of the template-mode property list), `schema/extras.json` (properties/options the real templates use that
the export lacks), `eval_template.py` (score a generated fieldMapping against a real one:
`.venv/bin/python eval_template.py "<template.pdf>" "<document.json>" [--no-extras]`).

Models: `qwen2.5:14b-instruct` maps, `qwen2.5:7b-instruct` verifies (see `MODEL` env var). Ollama must stay on localhost.
