# Tesla

A single Python script with a terminal menu for scanning NVIDIA models, viewing the last scan, and adding API keys.

Run it with Python 3.10 or newer on Linux or WSL.

```bash
python3 tesla.py
```

The scanner uses an existing local NVIDIA proxy on port 8080. To use another port, pass `--port`. The proxy must expose `/v1/models` and the inference endpoints for the models you want to test.

```bash
python3 tesla.py scan --filter nemotron
python3 tesla.py last
python3 tesla.py add-key
```

`add-key` saves to `.env` next to the script. Set `TESLA_ENV_FILE` to use your proxy's `.env` elsewhere. The latest report is saved in `.tesla/latest.json`.
