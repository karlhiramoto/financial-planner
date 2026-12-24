# CLAUDE.md — Claude Code Notes

@AGENTS.md

[`AGENTS.md`](./AGENTS.md) (imported above) holds the instructions shared by every agent: invariants, spec map, build and verification commands, workflow, and PR review criteria. This file holds only what is specific to Claude Code. Put anything that applies to all agents in `AGENTS.md`, not here.

## Automated PR Review

- [`.github/workflows/claude-code-review.yml`](./.github/workflows/claude-code-review.yml) runs `/code-review:code-review --comment` on every non-draft, same-repo, non-Dependabot PR. Its only allowed tool is `mcp__github_inline_comment__create_inline_comment`, so report findings as inline PR comments.
- Review against the criteria in `AGENTS.md` §5 and every section of [`REVIEW_CHECKLIST.md`](./REVIEW_CHECKLIST.md).

## Developing the Claude Code Plugin Packaging

- This `CLAUDE.md` is developer guidance only. It is not shipped as plugin context, which is why `claude plugin validate .` warns about it. Runtime advisor rules reach Claude Code sessions through `hooks/session_rules.py` (`SessionStart`), which injects [`rules/AGENTS.md`](./rules/AGENTS.md).
- [`.claude-plugin/plugin.json`](./.claude-plugin/plugin.json) must mirror the root `plugin.json` identity fields; for the MCP server it intentionally keeps direct `uv --directory "${CLAUDE_PLUGIN_ROOT}/server" run --frozen financial-planner-mcp --host-mode claude-code` args (no `--data-dir`, never `${CLAUDE_PLUGIN_DATA}`), while Antigravity's `mcp_config.json` routes through `scripts/launch_mcp.py`. `server/tests/test_plugin_manifests.py` enforces this; document changes in `design/00-architecture.md` §2.5.
- The Claude Code `PreToolUse` guard runs `hooks/readonly_guard.py --format claude`. Keep its output contract (empty stdout on allow, `permissionDecision: "deny"` on blocked tools) covered by tests.
