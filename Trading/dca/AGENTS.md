See README.md. Tooling via mise (`mise.toml`): `mise run install`, `mise run test`, `mise run lint`,
`mise run now` (this month's instruction), `mise run report` (the full study and the rule pages); ad hoc:
`mise exec -- python -m dca ...`.
Standalone package: no imports from Trading.*, perfectshape, mrscore or tradelab. Do not commit runs/ or data_cache/.
Layout: `src/dca/` = account.py (the account simulator: interest, margin, many start dates at once), policy.py
and strategy.py (the rules), exposure.py / rules.py / frontier.py (borrowing sized against the account, scored on
edge and drawdown), continuous.py (the Kelly rules), mega.py (3x funds), report.py + pages.py + mega_page.py with
`web/dca.html` / `dca_rule.html` (the report and one page per rule), cli.py. Policies must keep
`tests/test_dca.py::test_policies_use_yesterday_and_nothing_later` passing. Study scripts: `research/` (README there).
The pages are copied into the stock-market-data repo (docs/dca/), see its README.
