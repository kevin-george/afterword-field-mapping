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

The AI only picks which Afterword property each box holds. Everything else follows fixed rules taken from Afterword's own examples (see `template.py`). Anything unsure is listed under review notes, and boxes that match nothing are left empty.

## Files

| File | What it is |
|---|---|
| `app.py` | Web server and "Read completed forms" |
| `template.py` | "Set up a blank form" and its rules |
| `formread.py` | Reads fillable PDFs |
| `static/index.html` | The page |
| `schema/` | Afterword's property list, plus extras seen in their templates |
| `eval_template.py` | Scores the output against a real Afterword export: `.venv/bin/python eval_template.py form.pdf export.json` |
