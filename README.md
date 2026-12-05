# Afterword field-mapping demo

A local tool that helps Afterword onboard funeral-home forms. It runs on your own machine with [Ollama](https://ollama.com); no data leaves it.

## Setup

```sh
ollama pull qwen2.5:14b-instruct && ollama pull qwen2.5:7b-instruct
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

## Run

- `./run.sh`, then open http://localhost:8000
- `./share.sh` shares it over the internet with a password (the link changes on every start)

## What it does

Pick a mode at the top of the page:

1. **Read completed forms.** Upload filled forms for one person. The tool copies their values into Afterword's fields, which you can edit.
2. **Set up a blank form.** Upload a blank fillable PDF. The tool builds the form's Afterword `fieldMapping`. Check the table, fix anything wrong, then click **Download fieldMapping**.
3. **Read a price list** (in progress). Upload a funeral home's General Price List (PDF or Word). A document-extraction model (NuExtract3, local; install with `ollama pull numind/nuextract3:Q6_K`) reads the pages as images, so scans and odd layouts work too. It reads every item, its price as written and the kind of price (single, range, starting at, included, not offered), and matches it to a standard item from the FTC Funeral Rule list. Code does no parsing (no regular expressions). It checks that each name and price is printed in the document's text and each amount matches the price as written. Anything that does not match is flagged, as is any item the FTC requires that has no line. Pages the model could not read, or whose reply was cut off, are listed under review notes. Check the table, then click **Download CSV**. The CSV columns are provisional until Afterword shares its import format.

The AI makes every decision about what the document says: which Afterword property (and option) each box holds, who signs each signature box, which date box is the signing date, whether a row of small boxes is one split SSN, phone or date, whether a form is a state vital record and which boxes its staff fill, how a name or address splits into parts, and which radio option is which. Answers are held to the property list with Ollama's JSON-schema output, so the model cannot invent a property. Code only measures where boxes sit on the page, checks answers against the document, and writes each config object in Afterword's fixed format (taken from Afterword's own examples, see `template.py`). There are no regular expressions anywhere in the code: they break on new document layouts. Anything unsure is listed under review notes, and boxes that match nothing are left empty.

## Files

| File | What it is |
|---|---|
| `app.py` | Web server and "Read completed forms" |
| `template.py` | "Set up a blank form" and its rules |
| `formread.py` | Reads fillable PDFs |
| `static/index.html` | The page |
| `schema/` | Afterword's property list, plus extras seen in their templates |
| `pricelist.py` | "Read a price list": extraction template, standard items, checks, CSV |
| `samples/` | Made-up price lists (invented homes and prices) with hand-written answers, for testing |
| `eval_pricelist.py` | Scores a price list against answers: `.venv/bin/python eval_pricelist.py list.pdf answers.json` |
| `eval_template.py` | Scores the output against a real Afterword export: `.venv/bin/python eval_template.py form.pdf export.json` |
