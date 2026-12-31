#!/usr/bin/env bash
# secrets-scan-test.sh: what bin/secrets-scan.sh calls a credential, and that its
# mirror bin/lib/secret_shapes.py (the list `card` refuses) says the same.
#
# Pinned:
#   - each HARD token type is found, and a mention of the same type in prose, a
#     variable name or a document is not: a scanner that flags those gets turned off;
#   - the scanner and secret_shapes.py give the same answer for every line. The list
#     exists twice (a shell program and a Python module), so nothing else would
#     notice one of them falling behind;
#   - a credential at the start of a 200 KB line is a hit (exit 1), and a pointer word
#     there still makes the line a pointer: a `grep -q` that stopped reading at its
#     match would lose both to SIGPIPE under pipefail.
# The write-time guard on top of the scanner is secrets-guard-test.sh.
#
# Usage: secrets-scan-test.sh    (exit 0 all pass, 1 otherwise)
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd -P)"
SCAN="$HERE/../secrets-scan.sh"
[ -x "$SCAN" ] || { echo "FAIL: $SCAN missing or not executable"; exit 1; }
command -v python3 >/dev/null || { echo "FAIL: python3 required (it reads lib/secret_shapes.py)"; exit 1; }

T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "PASS: $1"; }
bad() { fail=$((fail+1)); echo "FAIL: $1"; [ $# -gt 1 ] && printf '    %s\n' "$2"; }
echo "secrets-scan-test:"

# One made-up value per token type, in the issuer's real length and alphabet. They are put
# together here: written out, they stop a push at GitHub and trip every other scanner.
mixed='Ab3dEf6hIj9kLm2nOp5qRs8tUv1wXy4zAb3dEf6h'  # 40 characters
hex64='0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef'
tokens=(  # the name the scanner gives, then the line
  github-token "gh""p_${mixed:0:36}"
  github-token "the login is gho_${mixed:0:36}, from gh"
  github-token "ghu_${mixed:0:36}"
  github-token "https://git:ghs_${mixed:0:36}@github.com"
  github-token "ghr_${hex64}0123456789ab"
  jwt "ghs_123456_eyJ${mixed:0:20}.eyJ$mixed.$mixed"
  tailscale-key "tskey-auth-k${mixed:0:11}CNTRL-${mixed:0:32}"
  tailscale-key "tskey-client-k${mixed:0:11}CNTRL-${mixed:0:32}?ephemeral=false"
  tailscale-key "tskey-api-abcDEF1CNTRL-${mixed:0:18}"  # as short as the one in Tailscale's documents
  npm-token "//registry.npmjs.org/:_auth=npm_${mixed:0:36}"
  huggingface-token "HF_TOKEN=hf_${mixed:0:34}"
  huggingface-token "{\"text\": \"the token:\\nhf_${mixed:0:34}\"}"
  stripe-live-key "sk_live_${mixed:0:24}"
  stripe-live-key "rk_live_51$mixed$mixed"
  slack-token "xoxb-${mixed:0:24}"
  slack-token "xapp-1-A0""123ABCDEF-1234567890123-$hex64"
  aws-access-key "AKIA""ABCDEFGH234567XY"
  aws-access-key "X-Amz-Credential=ASIA""ABCDEFGH234567XY%2F20260101%2Fus-east-1"
  aws-access-key "ASIA""ABCDEFGH234567XY"
)
: > "$T/tokens"; expected="" n=0
for ((i = 0; i < ${#tokens[@]}; i += 2)); do
  printf '%s\n' "${tokens[i + 1]}" >> "$T/tokens"
  expected+="t:$((++n)): ${tokens[i]}"$'\n'
done
expected="${expected%$'\n'}"
out="$("$SCAN" --stdin t < "$T/tokens")"; rc=$?
[ "$rc" = 1 ] && [ "$out" = "$expected" ] && ok "every token type is found by its name ($n lines)" \
  || bad "token types (exit $rc)" "$(diff <(printf '%s\n' "$expected") <(printf '%s\n' "$out"))"
out="$(printf '%s' "${tokens[-1]}" | "$SCAN" --stdin t)"; rc=$?
[ "$rc" = 1 ] && [ "$out" = "t:1: aws-access-key" ] && ok "a token that ends the text without a newline is found" || bad "token at the end of the text" "exit $rc: $out"

cat > "$T/mentions" <<'EOF'
gh auth token prints a gho_ token; Actions gets ghs_, an app login ghu_ and ghr_.
gho_REDACTED and ghs_<installation token>, in the variable gho_token_from_the_login_file
Make a tskey-auth key; tskey-client-<id>-<secret> is the OAuth client, tskey-api-kSynthetic-NotOne a test's.
npm_config_registry, npm_package_version and npm_execpath are npm's own variables
hf_transfer and hf_hub_download come with huggingface_hub; the prefix is hf_
sk_live_ and rk_live_ are Stripe's live keys, sk_live_... in its documents
Slack's xapp- token (xapp-1-...) opens the socket
ASIA, ASIA-PACIFIC, ASIAPACIFICREGIONALHEADQUARTERS and the prefix ASIA of a temporary key
EOF
out="$("$SCAN" --stdin t < "$T/mentions")"; rc=$?
[ "$rc" = 0 ] && [ -z "$out" ] && ok "a mention of a token type is not a token" || bad "mentions" "exit $rc: $out"

out="$(cat "$T/tokens" "$T/mentions" | python3 -I -c '
import sys
sys.path.insert(0, sys.argv[1])
import secret_shapes
for n, line in enumerate(sys.stdin, 1):
    name = secret_shapes.secret_hit(line)
    if name:
        print("t:%d: %s" % (n, name))' "$HERE/../lib")"
[ "$out" = "$expected" ] && ok "lib/secret_shapes.py gives the same answer for every line" \
  || bad "lib/secret_shapes.py differs" "$(diff <(printf '%s\n' "$expected") <(printf '%s\n' "$out"))"

long="$(head -c 200000 /dev/zero | tr '\0' x)"
out="$(printf '%s %s\n' "${tokens[1]}" "$long" | "$SCAN" --stdin t 2>&1)"; rc=$?
[ "$rc" = 1 ] && [ "$out" = "t:1: github-token" ] && ok "a token at the start of a 200 KB line is a hit, not a scan error" \
  || bad "token on a long line" "exit $rc: ${out:0:200}"
out="$(printf 'see the vault %s password: long-enough\n' "$long" | "$SCAN" --stdin t 2>&1)"; rc=$?
[ "$rc" = 0 ] && [ -z "$out" ] && ok "a pointer word at the start of a 200 KB line still makes it a pointer" \
  || bad "pointer on a long line" "exit $rc: ${out:0:200}"

# One grep per pattern for a text, however long: one per line made a scan of long files take over 15 minutes.
mkdir "$T/bin"; real="$(command -v grep)"
printf '#!/bin/sh\necho x >> "%s"\nexec "%s" "$@"\n' "$T/greps" "$real" > "$T/bin/grep"; chmod +x "$T/bin/grep"
{ for ((i = 0; i < 400; i++)); do echo "a plain line, number $i"; done; printf '%s\n' "${tokens[1]}"; } > "$T/many"
out="$(PATH="$T/bin:$PATH" "$SCAN" --stdin t < "$T/many")"; rc=$?; n="$(wc -l < "$T/greps")"
[ "$rc" = 1 ] && [ "$out" = "t:401: github-token" ] && [ "$n" -lt 40 ] && ok "a long text is read once per pattern ($n greps for 401 lines)" \
  || bad "greps for a long text" "exit $rc, $n greps: ${out:0:200}"
printf '#!/bin/sh\ncat >/dev/null\nexit 2\n' > "$T/bin/grep"
out="$(PATH="$T/bin:$PATH" "$SCAN" --stdin t < "$T/tokens" 2>/dev/null)"; rc=$?
[ "$rc" = 2 ] && [ -z "$out" ] && ok "a grep that cannot run is exit 2, never a clean text" || bad "failing grep" "exit $rc: $out"
out="$(printf 'one\0two\n\n%s\r\nsee the vault: password: long-enough\npassword: long-enough\n' "${tokens[1]}" | "$SCAN" --stdin t 2>&1)"; rc=$?
[ "$rc" = 1 ] && [ "$out" = $'t:3: github-token\nt:5: password-assignment' ] && ok "NUL bytes, empty lines and CRLF keep the line numbers right" \
  || bad "odd bytes" "exit $rc: $out"

echo
echo "secrets-scan-test: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
