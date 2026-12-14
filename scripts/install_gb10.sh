#!/usr/bin/env bash
# Install offline-deliverables on the Dell GB10 (ARM64, DGX OS / Ubuntu).
#   git clone https://github.com/balderasmx2/portable-deliverables ~/offline-deliverables
#   bash ~/offline-deliverables/scripts/install_gb10.sh
# Safe to re-run (also after `git pull`).
set -euo pipefail
trap 'echo; echo "!! INSTALL STOPPED (line $LINENO). Nothing is installed yet: send a screenshot of the lines above."' ERR
cd "$(dirname "$0")/.."
# conda's Python on PATH is not used (own Python below), but deactivate it to keep pip quiet.
command -v conda >/dev/null && conda deactivate 2>/dev/null || true
step() { echo; echo "==> [$1/4] $2"; }
step 1 "ffmpeg and a font for burn-ins"
command -v ffmpeg >/dev/null || sudo apt-get install -y ffmpeg
fc-list | grep -qi dejavu || sudo apt-get install -y fonts-dejavu-core || true
# The venv runs on the tool's own Python in .python/ (scripts/own_python.sh): Perplexity's sandbox only sees this
# folder, so it can neither exec nor read the stdlib of miniconda or /usr/lib.
step 2 "Own Python + virtual env (.python/, .venv/)"
bash scripts/own_python.sh
step 3 "This tool"
.venv/bin/pip install -q -e '.[test]'
mkdir -p demo orders
step 4 "Check: ffmpeg encoders"
.venv/bin/deliverables doctor
[ -x .venv/bin/deliverables ] || { echo "!! .venv/bin/deliverables missing after install"; exit 1; }
cat <<'MSG'

==> Done. Installed: ~/offline-deliverables/.venv/bin/deliverables
Put clips for Perplexity in ~/offline-deliverables/demo/ (the chat only sees this folder).
Pick formats:  ~/offline-deliverables/.venv/bin/deliverables ui      (from this Terminal)
MSG
