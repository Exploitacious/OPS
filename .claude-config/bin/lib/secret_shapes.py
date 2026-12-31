"""secret_shapes: the secret-shape scan used by bin/card.

Why a module: the patterns are data about what a credential looks like, kept
apart from card's command logic so a second tool that must refuse the same
shapes can import them instead of copying them. The lists are mirrored from
bin/secrets-scan.sh, which backs hooks/secrets-guard.sh (its HARD patterns
always, its SOFT assignment patterns unless the line reads as a pointer). They
are mirrored, not imported: that scanner is a shell program with no importable
module. Change both lists together: bin/tests/secrets-scan-test.sh feeds both the
same lines and fails when they differ. Standard library only.
"""

import re

SECRET_HARD = [(n, re.compile(p)) for n, p in (
    ("github-token", r"ghp_[A-Za-z0-9]{20,}|gh[ousr]_[A-Za-z0-9]{36,}"),
    ("github-pat", r"github_pat_[A-Za-z0-9_]{20,}"),
    ("openai-anthropic-key", r"(^|[^A-Za-z0-9/_-])sk-[A-Za-z0-9_-]{20,}"),
    ("anthropic-key", r"sk-ant-[A-Za-z0-9_-]{20,}"),
    ("slack-token", r"xox[baprs]-[A-Za-z0-9-]{10,}|xapp-[0-9]-[A-Z0-9]{8,}-[0-9]{8,}-[A-Za-z0-9]{32,}"),
    ("aws-access-key", r"AKIA[0-9A-Z]{16}|ASIA[A-Z2-7]{16}([^A-Za-z0-9]|$)"),
    ("google-api-key", r"AIza[0-9A-Za-z_-]{30,}"),
    ("gitlab-pat", r"glpat-[A-Za-z0-9_-]{20,}"),
    ("tailscale-key", r"tskey-[a-z]+-[0-9A-Za-z]+CNTRL-[0-9A-Za-z]{16,}"),
    ("npm-token", r"npm_[A-Za-z0-9]{36,}"),
    ("huggingface-token", r"(^|[^A-Za-z0-9]|\\[nrt])hf_[A-Za-z0-9]{34,}"),
    ("stripe-live-key", r"[sr]k_live_[A-Za-z0-9]{24,}"),
    ("private-key-block", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("jwt", r"eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{10,}"),
    ("age-secret-key", r"AGE-SECRET-KEY-(?:PQ-)?1[A-Z0-9]{20,}"),
    ("sshpass-flag-password", r"""sshpass\s+-p\s*["'`]?[^<$"'`\s]\S{5,}"""),
    ("mysql-inline-password", r"mysql[a-z]*\b.*\s-p[^<$\s-]\S{4,}"),
    ("curl-user-password", r"(curl|wget)\b.*\s(-u|--user)[\s=]+[^\s:<$]+:[^\s<$]{3,}"),
    ("env-var-password", r"""(SSHPASS|PGPASSWORD|MYSQL_PWD)=["'`]?[^<$"'`\s]\S{5,}"""),
)]
SECRET_SOFT = [(n, re.compile(p, re.I)) for n, p in (
    ("password-assignment", r"""(password|passwd)["']?\s*[:=]\s*["'`]?[^\s"'`]{8,}"""),
    ("secret-assignment", r"""(api[_-]?key|api[_-]?token|access[_-]?token|client[_-]?secret|auth[_-]?token)"""
                          r"""["']?\s*[:=]\s*["'`]?[A-Za-z0-9_/+.=-]{16,}"""),
)]
SECRET_POINTER = re.compile(r"(sops|vault|1password|\.env|redacted|<[a-z-]+>|placeholder|example|"
                            r"pointer|see )", re.I)


def secret_hit(value):
    """The name of the first secret shape in VALUE, or None (scanned line by line)."""
    for line in (value or "").splitlines() or [""]:
        for name, pattern in SECRET_HARD:
            if pattern.search(line):
                return name
        if not SECRET_POINTER.search(line):
            for name, pattern in SECRET_SOFT:
                if pattern.search(line):
                    return name
    return None
