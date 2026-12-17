# r3sume

Local web app to tailor a LaTeX resume for a job description. Uses OpenCode CLI to rewrite only the `Skills` section, then compiles PDF via Docker. Includes a TeX editor with live PDF preview.

## Requirements

- Python 3
- Docker
- [OpenCode CLI](https://opencode.ai) installed and configured (`opencode` in PATH)

## Setup

```bash
git clone https://github.com/pr4j3sh/r3sume.git
cd r3sume
docker pull texlive/texlive:latest
python3 app/server.py
```

Open http://127.0.0.1:3142

## Base template (required)

`main.tex` is your base resume template and is not included in this repo (personal data).  
On first run, paste your LaTeX resume (`.tex`) into the editor and click **Save as base template**. It is saved locally as `main.tex`.

## Usage

1. Set/save your base `main.tex` template.
2. Paste a job description and click **Tailor Resume**.
3. Review the diff/logs, edit the TeX if needed, and download PDF/TEX.

Tailoring rule: only `\section{Skills}` is changed (JD keywords added, existing skills kept). Other sections are preserved.

## Environment variables

- `R3SUME_HOST` (default `127.0.0.1`)
- `R3SUME_PORT` (default `3142`)
- `OPENCODE_BIN` (default `opencode`)
- `DOCKER_BIN` (default `docker`)
- `TEX_IMAGE` (default `texlive/texlive:latest`)

## systemd (user service)

Edit `systemd/r3sume.service` and replace `/path/to/r3sume` with your local path, then:

```bash
mkdir -p ~/.config/systemd/user
cp systemd/r3sume.service ~/.config/systemd/user/r3sume.service
systemctl --user daemon-reload
systemctl --user enable --now r3sume.service
```

Logs: `journalctl --user -u r3sume.service -f`
