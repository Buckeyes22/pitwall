"""Shell wrapper text for ``pitwall agents shell-init``.

The wrappers let a shell change into a run's isolated worktree through
``pwcd <id>``. They are pure text: this module imports only the standard
library and is imported lazily by the CLI, so ``shell-init`` pays for nothing
else.
"""

from __future__ import annotations

_POSIX_HEADER = (
    "# pitwall pwcd: change into a run's isolated worktree.\n"
    '# usage: eval "$(pitwall agents shell-init bash)"  then  pwcd <dispatch-id>\n'
)
_FISH_HEADER = (
    "# pitwall pwcd: change into a run's isolated worktree.\n"
    "# usage: pitwall agents shell-init fish | source  then  pwcd <dispatch-id>\n"
)

_POSIX_BODY = """\
pwcd() {
    local _pwcd_file _pwcd_status _pwcd_target
    _pwcd_file=$(mktemp "${TMPDIR:-/tmp}/pitwall-cd.XXXXXX") || return 1
    PITWALL_AGENTS_CD_FILE="$_pwcd_file" pitwall agents runs path --cd "$@"
    _pwcd_status=$?
    if [ "$_pwcd_status" -eq 0 ] && [ -s "$_pwcd_file" ]; then
        _pwcd_target=$(cat "$_pwcd_file")
        cd "$_pwcd_target" || _pwcd_status=$?
    fi
    rm -f "$_pwcd_file"
    return "$_pwcd_status"
}
"""

_FISH_BODY = """\
function pwcd
    set -l _pwcd_tmp /tmp
    if set -q TMPDIR
        set _pwcd_tmp $TMPDIR
    end
    set -l _pwcd_file (mktemp "$_pwcd_tmp/pitwall-cd.XXXXXX"); or return 1
    set -lx PITWALL_AGENTS_CD_FILE $_pwcd_file
    pitwall agents runs path --cd $argv
    set -l _pwcd_status $status
    if test $_pwcd_status -eq 0; and test -s $_pwcd_file
        set -l _pwcd_target (cat $_pwcd_file)
        builtin cd $_pwcd_target; or set _pwcd_status $status
    end
    rm -f $_pwcd_file
    return $_pwcd_status
end
"""


def render(shell: str, *, quiet: bool = False) -> str:
    """Return the wrapper function for ``shell``; ``quiet`` drops the header comments."""
    if shell in ("bash", "zsh"):
        header, body = _POSIX_HEADER, _POSIX_BODY
    elif shell == "fish":
        header, body = _FISH_HEADER, _FISH_BODY
    else:
        raise ValueError(f"unknown shell {shell!r}")
    return ("" if quiet else header) + body
