# frankencargo: keeping in step with Flight Centre's Cargo

frankencargo started as a copy of Flight Centre's Cargo (the psccfc repository).
Until frankencargo is fully usable, Cargo may still change in Flight Centre,
and every such change is carried over to frankencargo.

## Baseline

Everything below is in step with **psccfc ba5258a** (2026-11-28).

| Flight Centre (psccfc) | frankencargo | How |
|---|---|---|
| `psccfc/cargo/*.py` | `frankencargo/engine/*.py` | copied; only the imports changed |
| `psccfc/data/b744f.json` | `frankencargo/data/b744f.json` | copied |
| `tests/test_cargo_engine.py`, `tests/test_cargo_loading.py` | `frankencargo/engine/tests/` | copied, without the tests of Flight Centre's own code |
| `psccfc/web/static/js/cargo.js`, `css/cargo.css`, `css/style.css` | `frankencargo/web/static/` | copied, then adapted (aircraft fields, texts) |
| `psccfc/web/templates/cargo*.html` | `frankencargo/web/templates/` | copied, then adapted |
| `psccfc/web/cargo_loader.py` | `frankencargo/loader.py` | ported (one aircraft, one Trip) |
| `psccfc/web/routes_cargo.py` | `frankencargo/webui.py` | ported (the parts the page uses) |

## Carrying a change over

1. `git -C ~/psccfc log --oneline ba5258a..HEAD -- psccfc/cargo psccfc/data/b744f.json
   psccfc/web/cargo_loader.py psccfc/web/routes_cargo.py psccfc/web/static/js/cargo.js
   psccfc/web/static/css/cargo.css psccfc/web/templates/cargo*.html tests/test_cargo_*.py`
1. Engine and data: the diff with the paths and `from psccfc.cargo import` rewritten
   applies as it is (`git apply`); new engine tests are added by hand.
1. Page script, styles and templates: apply the diff; where it doesn't apply,
   carry the change over by hand around frankencargo's adaptations.
1. Loader and routes: carry the behaviour over into `loader.py` and `webui.py`
   (Flight Centre's database, users, Airframes and many sims have no counterpart).
1. `make`, then move the baseline above to the new commit.
