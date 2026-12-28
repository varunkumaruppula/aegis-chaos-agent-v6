#!/bin/bash
# Every scanner, one after another; each writes its full output to results/scan/ and one line to the summary.
#   SCAN_BIN=/path/to/scanners TOOLS_BIN=/path/to/gitleaks-trivy-hadolint tools/scan.sh
set -u
cd "$(dirname "$0")/.."
S=${SCAN_BIN:-/home/claude/venvs/scan/bin}
T=${TOOLS_BIN:-/home/claude/dl/tools/bin}
OUT=results/scan
mkdir -p "$OUT"
SUMMARY=$OUT/summary.txt
: > "$SUMMARY"
CODE=$(git ls-files '*.py' | grep -v -e '^proof/generated/' -e '^exam/sources/')
line() { printf '%-12s %s\n' "$1" "$2" | tee -a "$SUMMARY"; }

"$S/ruff" check --output-format concise --select E,F,W,B,S,UP,SIM,RUF --ignore S101,S311,E501,RUF001,RUF002,RUF003 \
  $CODE > "$OUT/ruff.txt" 2>&1
line ruff "$(tail -1 "$OUT/ruff.txt")"

"$S/mypy" --ignore-missing-imports --no-error-summary --python-executable /home/claude/venvs/chaos/bin/python \
  $(echo "$CODE" | grep -v '^tests/') > "$OUT/mypy.txt" 2>&1
line mypy "$(grep -c ': error:' "$OUT/mypy.txt") type findings (details in mypy.txt)"

"$S/bandit" -q -f txt -r . -x ./proof/generated,./exam/sources,./tests,./.git > "$OUT/bandit.txt" 2>&1
line bandit "$(grep -E '^\s+(Low|Medium|High):' "$OUT/bandit.txt" | head -3 | tr -s ' ' | tr '\n' ' ')"

"$S/semgrep" scan --metrics=off --quiet --config p/python --config p/security-audit --config p/secrets \
  --config p/dockerfile --json -o "$OUT/semgrep.json" . > "$OUT/semgrep.log" 2>&1
line semgrep "$(python3 -c "import json;d=json.load(open('$OUT/semgrep.json'));r=d['results'];import collections;print(len(r),'findings',dict(collections.Counter(x['extra']['severity'] for x in r)))")"

"$S/pip-audit" -r requirements.lock --progress-spinner off > "$OUT/pip-audit.txt" 2>&1
case $? in
  0) line pip-audit "0 known vulnerabilities" ;;
  1) line pip-audit "$(grep -cE '^[A-Za-z0-9_.-]+ +[0-9][^ ]* +[A-Z]' "$OUT/pip-audit.txt") known vulnerabilities (details in pip-audit.txt)" ;;
  *) line pip-audit "did not run: $(grep -m1 ERROR "$OUT/pip-audit.txt")" ;;
esac

"$T/gitleaks" git --no-banner --config .gitleaks.toml --report-format json --report-path "$OUT/gitleaks.json" . \
  > "$OUT/gitleaks.log" 2>&1
line gitleaks "$(python3 -c "import json;print(len(json.load(open('$OUT/gitleaks.json'))),'leaks')")"

for f in tools/services.Dockerfile; do "$T/hadolint" "$f"; done > "$OUT/hadolint.txt" 2>&1
line hadolint "$(wc -l < "$OUT/hadolint.txt") findings"

"$S/cyclonedx-py" requirements requirements.lock -o "$OUT/sbom.cdx.json" > "$OUT/sbom.log" 2>&1
line sbom "$(python3 -c "import json;print(len(json.load(open('$OUT/sbom.cdx.json'))['components']),'components')")"

"$T/trivy" fs --quiet --scanners vuln,misconfig,secret --format json -o "$OUT/trivy.json" . > "$OUT/trivy.log" 2>&1 \
  && line trivy "$(python3 -c "
import json;d=json.load(open('$OUT/trivy.json'))
v=sum(len(r.get('Vulnerabilities') or []) for r in d.get('Results',[]))
m=sum(1 for r in d.get('Results',[]) for x in (r.get('Misconfigurations') or []) if x.get('Status')=='FAIL')
s=sum(len(r.get('Secrets') or []) for r in d.get('Results',[]))
print(v,'vulnerabilities,',m,'misconfigurations,',s,'secrets')")" \
  || line trivy "did not run: $(tail -1 "$OUT/trivy.log")"
