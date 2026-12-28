# Console helper for the public-key-only USB recovery kit.
# Public keys only; this Makefile never adds private key material.
SHELL := /bin/bash
.DEFAULT_GOAL := help

KIT_DIR := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
ACCOUNT ?=
KEY_BUNDLE ?= authorized_keys.hermes
KEY_PATH := $(if $(filter /%,$(KEY_BUNDLE)),$(KEY_BUNDLE),$(KIT_DIR)/$(KEY_BUNDLE))
REPORT_DIR ?=
EXTRA_ARGS ?=
LOG_DIR ?= $(abspath $(KIT_DIR)/../recovery-logs)
SUDO ?= sudo

.PHONY: help verify recover dry-run diagnose

help:
	@printf '%s\n' \
	  'USB recovery kit console targets:' \
	  '  make verify                                      verify SHA256SUMS' \
	  '  make dry-run ACCOUNT=<account>                   show planned changes (no writes)' \
	  '  make recover ACCOUNT=<account> [REPORT_DIR=DIR]  repair authorized_keys + permissions' \
	  '  make diagnose [LOG_DIR=DIR]                     save read-only FIPS/network/SSH log on USB' \
	  '' \
	  'Account names: node-e/node-g -> fleet; node-b/node-a -> fleet' \
	  'Optional: KEY_BUNDLE=<path> EXTRA_ARGS="--..."'

verify:
	@cd "$(KIT_DIR)" && sha256sum -c SHA256SUMS

recover: verify
	@test -n "$(ACCOUNT)" || { echo 'make recover: ACCOUNT is required (e.g. ACCOUNT=fleet)' >&2; exit 2; }
	@test -f "$(KEY_PATH)" || { echo 'make recover: key bundle not found: $(KEY_PATH)' >&2; exit 2; }
	@cd "$(KIT_DIR)" && $(SUDO) ./recover_hermes_access.sh --account "$(ACCOUNT)" --keys "$(KEY_PATH)" $(if $(REPORT_DIR),--report-dir "$(REPORT_DIR)",) $(EXTRA_ARGS)

dry-run: verify
	@test -n "$(ACCOUNT)" || { echo 'make dry-run: ACCOUNT is required (e.g. ACCOUNT=fleet)' >&2; exit 2; }
	@test -f "$(KEY_PATH)" || { echo 'make dry-run: key bundle not found: $(KEY_PATH)' >&2; exit 2; }
	@cd "$(KIT_DIR)" && $(SUDO) ./recover_hermes_access.sh --dry-run --account "$(ACCOUNT)" --keys "$(KEY_PATH)" $(if $(REPORT_DIR),--report-dir "$(REPORT_DIR)",) $(EXTRA_ARGS)

diagnose: verify
	@cd "$(KIT_DIR)" && $(SUDO) ./collect_diagnostics.sh "$(LOG_DIR)"
