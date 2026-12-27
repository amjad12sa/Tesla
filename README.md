# Tesla

Tesla is a terminal console and OpenAI-compatible loopback proxy for NVIDIA NIM. It discovers the live NVIDIA catalog, tests models through the proxy, and keeps the latest result on disk.

## Start on WSL or Linux

Use Bash and Python 3.10 or later. From the project directory, run the installer once.

```bash
bash install.sh
source ~/.bashrc
tesla
```

The installer creates an isolated environment and a `tesla` alias in `~/.bashrc`. New Bash terminals can run it from any directory. The terminal menu lets you run a scan, see the latest report, add or list keys, and start the local proxy.

The same alias also accepts subcommands for direct use in the terminal.

```bash
tesla add-key
tesla keys
tesla scan
tesla last
tesla serve
```

`scan` uses a running Tesla proxy on port 8080 when available and otherwise starts a temporary loopback proxy from the same configuration. To require a specific running Tesla instance, pass `--port`. Use `--filter` to scan model IDs containing a particular string.

```bash
tesla serve --port 8081                          # first terminal
tesla scan --port 8081 --filter embed            # second terminal
```

## Scan results

Tesla probes NVIDIA chat, embeddings, text completion, and decision endpoints. A model is `ONLINE` when the proxy returns HTTP 200 with a result of the expected type. The report also records the endpoint, HTTP status, and elapsed time. HTTP 202 is `PENDING` if the invocation has not completed after polling. Catalog entries that require an unsupported protocol or request type stay visible as `UNSUPPORTED`. A text smoke test on a multimodal model checks its text endpoint only.

Probes run sequentially with a delay. Tesla honors `Retry-After`, stops the scan when rate limiting persists, and marks remaining models `NOT TESTED`. A scan makes real inference calls against the configured NVIDIA account. The latest completed or interrupted scan is stored in `.tesla/latest.json`. `last` reads that file locally. For existing installations, it can also display the successful model IDs from a legacy `working_models.txt` until the first Tesla scan.

## Proxy and keys

- The proxy runs in the foreground. Its default base URL is `http://127.0.0.1:8080/v1`. Choose another port in the menu or use `tesla serve --port 8081`. `/v1/models` returns the live catalog. `/v1/chat/completions` supports streaming, and the proxy keeps its legacy `/api/tags`, `/api/show`, and compatibility routes.
- Add keys through `add-key`. Tesla writes them to the local `.env` with owner-only permissions and reloads configuration on subsequent inference requests. Existing `NVIDIA_API_KEY`, numbered `NVIDIA_API_KEY_2` variables, and `DISABLED_KEYS` continue to work. Shell variables take precedence over `.env`.
- Requests begin with an active key in round-robin order. NVIDIA HTTP 401 responses remove that credential from the current server's pool and allow another configured key to be tried. HTTP 403, 404, and 429 pass through to the client. Request logs record key slot numbers and timing.
- Keep the proxy on loopback. Clients that can reach its listening address can submit requests using your configured NVIDIA credentials.

Existing users can keep their `.env` and continue to run `python3 proxy.py` or `python3 check_models.py [substring]`. Restart any old proxy process to load the new server code. The legacy checker command still updates `working_models.txt` with the successful models.

[NVIDIA chat API](https://docs.api.nvidia.com/nim/reference/llm-apis) · [NVIDIA retrieval API](https://docs.api.nvidia.com/nim/reference/retrieval-apis) · [NVIDIA decision API](https://build.nvidia.com/nvidia/nemotron-3.5-decision-8b/apireference)
