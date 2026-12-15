# Live acceptance run of SPEC.md §8 against a running server (README, "Acceptance checks").
# A full run pays $0.50 of test USDC (one token-price call, five estimates, four value results), so CI never runs it.
#
#   make accept BASE_URL=http://127.0.0.1:4021 [PYTEST_ARGS="-k leak"]

.PHONY: accept
accept:
ifndef BASE_URL
	$(error BASE_URL is required, e.g. make accept BASE_URL=http://127.0.0.1:4021)
endif
	BASE_URL="$(BASE_URL)" uv run pytest acceptance -m accept --tb=short $(PYTEST_ARGS)
