# Afterword field-mapping demo

A local tool that helps Afterword onboard funeral-home forms. It runs on your own machine with [Ollama](https://ollama.com); no data leaves it.

## Setup

```sh
ollama pull qwen2.5:14b-instruct && ollama pull qwen2.5:7b-instruct && ollama pull numind/nuextract3:Q6_K
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

## Run

- `./run.sh`, then open http://localhost:8000
- `./share.sh` shares it over the internet with a password, using Tailscale Funnel (needs Tailscale signed in; the address stays the same). If `allowed_ips.txt` exists, only the addresses listed in it can connect.

## What it does

Pick a mode at the top of the page:

1. **Read completed forms.** Upload filled forms for one person. The tool copies their values into Afterword's fields, which you can edit.
2. **Set up a blank form.** Upload a blank fillable PDF. The tool builds the form's Afterword `fieldMapping`. Check the table, fix anything wrong, then click **Download fieldMapping**.
3. **Read a price list.** Upload a funeral home's General Price List (PDF or Word) to match items against the FTC Funeral Rule standard list, review flags, and download CSV.
