# Synthetic research contracts

These four linked JSON records demonstrate feature-set, model, signal and policy
interfaces. They are EXAMPLE_ONLY, SYNTHETIC_ONLY and NON_EVIDENTIARY. They contain
no fitted model or executable trading strategy. The policy threshold is an
illustrative fixture, not a calibrated value.

The public regression `backtest/tests/test_research_program.py` loads the records
through the production contracts, checks their identities and verifies links.
Put actual research definitions outside this repository; `/research/` is ignored.
