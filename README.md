# Bitacora Updater

Automates Jira worklog import into the Google Sheets bitacora.

## Setup

Install dependencies:

```bash
pip3 install -r requirements.txt
```

The wrapper prefers `/Users/santi/.pyenv/versions/3.11.9/bin/python` so it works from scheduled jobs that do not load the interactive zsh environment. Override it if needed:

```bash
PYTHON=/path/to/python ./run_bitacora.sh
```

Add the Jira API token:

```bash
./setup_jira_token.sh
```

Place the Google service-account credentials file next to the scripts:

```text
sheets_credentials.json
```

This file is intentionally ignored by git.

## Usage

Auto-fill incomplete weeks:

```bash
./run_bitacora.sh
```

Update a specific week:

```bash
./run_bitacora.sh --week 2026-04-27
```

Preallocate blank activity rows before the table's `TOTAL` row:

```bash
./run_bitacora.sh --add-rows 10
```

Create week blocks through a future date:

```bash
./run_bitacora.sh --ensure-through 2026-07-17
```

Options can be combined:

```bash
./run_bitacora.sh --week 2026-07-13 --add-rows 10 --ensure-through 2026-07-17
```

From zsh, the dotfiles command points here:

```bash
bitacora-update
bitacora-update --week 2026-04-27
```

The misspelled compatibility alias also works:

```bash
bitcora-update
```
