# MiniMax Code routing

Pitwall can send a prompt to MiniMax Code using the signed-in MiniMax account. The profile names a
registered MiniMax model, and the shim supplies the workspace and permission mode.

## Safe check

Run `pitwall agents harnesses` and check that MiniMax Code has a binary path and version. This
checks the local CLI contract; it does not prove login, quota, or that a model request will work.
Hermetic checks use a fake CLI: `uv run --frozen pytest tests/agents/test_mcode.py -q -p no:cov`.

A live dispatch uses the signed-in account. Start with a small prompt in a scratch workspace and
check the answer, token-usage record, and `SHIM-DONE exit=0` result.

## Common confusion

M3.1 Flash is the default. M4, M3.1 Flash and the explicit legacy Preview ID support
`--effort`. M3 and M2.7 reject it. The 0.6.12 client needs the Preview ID.
Check production Flash and M4 with the pinned 0.8.8 client. In the default `smart` permission
mode, a declined command can look successful to the CLI; Pitwall recognizes
`HOST_CAPABILITY_UNAVAILABLE` and records exit `77`. `PITWALL_AGENTS_UNRESTRICTED=1` selects `full`
permission mode.

Check question: does `mcode --version` prove that the MiniMax account is signed in? No.

Read [the MiniMax Code route guide](../../docs/agents/mcode.md) for setup and supported routes.
