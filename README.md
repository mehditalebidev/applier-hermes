# Applier for Hermes

A local job tracker, résumé tailor and browser application worker. It finds jobs, scores them against your profile, writes a tailored résumé and cover letter (LaTeX → PDF), helps you fill employer application forms, and tracks every application. All data stays on your computer in SQLite. An AI agent ([Hermes Agent](https://github.com/NousResearch/hermes-agent)) can operate it through a local JSON API, but the web dashboard works on its own.

```
company boards, job boards, alert e-mails, pasted links
        │
        ▼
discover ──► score (LLM, JSON Schema) ──► tailor résumé + letter ──► fact check ──► LaTeX → PDF
                                                                                    │
dashboard (127.0.0.1:8766) ◄── track: timeline, attempts, Gmail status ◄── apply (Playwright, you review)
```

> **Important.** The tool never shares passwords or 2FA codes, and an empty `apply.auto_submit` list means that you review each form before you submit it. You are responsible for what you send to employers. Obey the terms of each job site.

## Quick start

1. Install [uv](https://docs.astral.sh/uv/), Python 3.12 or later, and a LaTeX engine (Tectonic, latexmk or pdflatex).
2. Install the dependencies and the browser:

   ```bash
   uv sync --frozen
   .venv/bin/playwright install chromium
   ```

3. Make your profile. Copy the sample, then write your own facts:

   ```bash
   cp config/profile.sample.yaml config/profile.yaml
   ```

   Or import an existing LaTeX résumé: `.venv/bin/jt import-profile RESUME.tex`.
4. Edit the search filters in `config/settings.yaml` and the watched companies in `config/companies.yaml`.
5. Start the server:

   ```bash
   ./start.sh
   ```

Open <http://127.0.0.1:8766>. An optional systemd user unit is in `applier-hermes.service`.

**Phone / other devices on the home Wi-Fi:** with `server.lan_access: true` (default in this copy) the server also listens on the network, but only private-network devices that opened the key link get in (`.venv/bin/jt lan-link` prints it; `--rotate` revokes old links and phone sessions). The Hermes control API stays PC-only. The firewall must allow the port once: `sudo ufw allow from 192.168.0.0/24 to any port 8766 proto tcp comment applier-hermes`. A router DHCP reservation keeps the address stable.

Keep this server running while a browser application is in progress. Do not start a second worker on the same data. The ordinary launcher does **not** start scheduled discovery, Gmail sync, or background scoring. `./start.sh --scheduler` explicitly enables them. It does not by itself authorize automatic submissions. For agent operations and provider setup see [the Hermes guide](HERMES.md).

The browser worker requires Playwright Chromium (`.venv/bin/playwright install chromium` if missing). PDF generation requires Tectonic, latexmk, or pdflatex. A visible browser needs a desktop session. Job rows and the dashboard work without browser or Gmail setup.

## Workflow

- **Discover and score:** watched company boards, job-board searches, an entered URL or pasted posting, or job-alert email. Edit sources and filters in `config/companies.yaml` and `config/settings.yaml`. The scoring threshold controls shortlisting, not permission to apply.
- **Tailor:** the configured model selects facts from `config/profile.yaml`; deterministic source-ID/skill checks and a separate model fact check flag unsupported claims. Document versions are rendered with LaTeX. Review notes and render errors before use.
- **Apply:** start a job through Hermes or the job page. Playwright opens the employer form, chooses answers from the facts bank, attaches documents and advances pages. An empty `apply.auto_submit` list means review, not submit. Sign-in, sign-up, 2FA and CAPTCHA are manual; do not share passwords or codes with the tracker. Email applications are drafts, not automatically sent mail. LinkedIn Easy Apply and Indeed Apply are not supported.
- **Track:** timeline, documents, application attempts, and optional Gmail classifications stay in the local database. A missing receipt is not evidence that a click failed; reconcile it rather than submitting again.

## Models

Model calls are tool-free and every answer is validated against a JSON Schema. Configure `llm` in `config/settings.yaml`:

```yaml
llm:
  backend: hermes        # installed Hermes providers and logins (default)
  provider: xai-oauth    # "" = Hermes main model; or anthropic, openrouter, nous, openai-codex …
  fast_model: grok-4.3   # scoring, fact checks, mail classification
  smart_model: ""        # tailoring, form answers, imports ("" = fast_model)
```

`backend: openai` with `base_url` and `fast_model` uses any OpenAI-compatible server (Ollama, vLLM, llama.cpp, OpenRouter, `hermes proxy`); put its key in `JT_LLM_API_KEY`. Every key can be overridden with `JT_LLM_<KEY>`.

## Operating from Hermes

`.venv/bin/jt-agent` drives the running tracker over a loopback JSON API (`/api/applier-hermes/v1`): list and inspect jobs, discover, score, tailor, approve documents, prepare applications, poll runs, submit/continue/cancel, and start bounded batches. See [HERMES.md](HERMES.md) for commands, run states and rules.

## Job sources

The **Sources** page (`/sources`) lists automatic collectors separately from supplementary browser-review sites. **HiringCafe** is included as a supplementary source for Munich-area backend/.NET/AI roles and Germany-eligible remote work. It is not scraped by **Find jobs**; use its browser filters, verify live roles on the employer's website, and import the original employer posting through **Add job**. The list is configured under `discovery.review_sources` in `config/settings.yaml`.

## Profile, documents and Gmail

`config/profile.yaml` is the authoritative facts bank. To bootstrap it from a résumé, `jt import-profile RESUME.tex [LETTER.tex]` creates a profile; review all facts. `jt import-template resume RESUME.tex` and `jt import-template cover_letter LETTER.tex` customize the layout. Use `.venv/bin/jt` for all commands in this checkout.

Gmail is optional and separately authorized. For tracking and Gmail drafts, enable the Gmail API, use a Desktop OAuth client with `gmail.readonly` and `gmail.compose`, save the client as `data/client_secret.json`, then run `.venv/bin/jt gmail-auth` and complete consent yourself. The code creates drafts, not sent messages. Treat the token as sensitive: the compose scope is broader than drafts alone. Without Gmail authorization the tracker can save an `.eml` for manual use.

`data/` contains the SQLite database, document versions, screenshots, browser sessions and potentially OAuth tokens. Keep it private, as well as `config/profile.yaml`, `config/photo.*`, and `resume/`. Model inputs are sent to the configured inference provider; local storage does not mean local inference. Back up `data/` before moving this project. For a copied database with stale absolute paths, `python -m app.relocate --old-data OLD_ABSOLUTE_DATA_DIR` previews rebasing; `--apply` commits. This examines only files under the current data directory. Missing copies are reported and their obsolete references cleared on apply.

## Tests

```bash
.venv/bin/python -m pytest -q
```

Tests use separate SQLite databases, the sample profile, and local browser fixtures. A skipped browser test is not a successful browser verification; install Chromium and rerun. No global Hermes skill, profile, cron job, or systemd unit is required.

## Contributing

Contributions are welcome.

1. Fork the repository and make a branch for your change.
2. Make your change. Run `uv run pytest` and make sure that it passes.
3. Do not commit secrets, `.env` files or personal data.
4. Open a pull request. Describe what you changed and why.

For a large change, open an issue first so that we can discuss it.

## License

MIT. See [LICENSE](LICENSE).
