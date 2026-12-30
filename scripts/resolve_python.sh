#!/usr/bin/env bash

# Code version: v1.5.9-codex.0

_python_required_modules() {
	local mode="${1:-version}"
	case "$mode" in
		iphone_mcp)
			printf '%s\n' PIL
			;;
		runtime|test|quality)
			printf '%s\n' flask playwright yt_dlp pyarrow PIL markdown_it tiktoken
			;;
	esac
	case "$mode" in
		test)
			printf '%s\n' pytest bs4
			;;
		quality)
			printf '%s\n' ruff pytest pytest_cov bs4 pip_audit
			;;
	esac
}

_python_platform_candidates() {
	case "$(uname -s 2>/dev/null || true)" in
		Darwin)
			printf '%s\n' \
				"/usr/local/bin/python3" \
				"/opt/homebrew/bin/python3" \
				"/Library/Frameworks/Python.framework/Versions/Current/bin/python3"
			;;
		Linux)
			printf '%s\n' "/usr/local/bin/python3"
			;;
	esac
}

_python_requirements_compatible() {
	local candidate="$1"
	local mode="$2"
	local checker="$3/scripts/check_python_requirements.py"
	local requirements="$3/requirements.txt"
	"$candidate" -c \
		'import runpy, sys; checker = sys.argv[1]; sys.argv = sys.argv[1:]; runpy.run_path(checker, run_name="__main__")' \
		"$checker" "$mode" "$requirements" --check-imports
}

resolve_python_bin() (
	local mode="${1:-version}"
	local project_root caller_dir
	caller_dir="$(pwd -P)" || return 1
	project_root="$(CDPATH= cd -- "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)" || return 1
	local candidate
	local version_check='import sys; raise SystemExit(sys.version_info[:2] < (3, 14))'
	local explicit_candidate="${AGENTIC_CONTEXT_PYTHON:-${CACHELIKES_PYTHON:-}}"
	local candidates=()

	if [[ "$mode" == test || "$mode" == quality ]]; then
		version_check='import sys; raise SystemExit(sys.version_info[:2] != (3, 14))'
	fi

	if [[ -n "$explicit_candidate" ]]; then
		if [[ "$explicit_candidate" != */* ]]; then
			explicit_candidate="$(type -P -- "$explicit_candidate")" || return 1
		fi
		candidates=("$explicit_candidate")
	else
		candidates=(
			"$(type -P python3 || true)"
			"$(type -P python || true)"
			"$(type -P python3.14 || true)"
		)
		while IFS= read -r candidate; do
			candidates+=("$candidate")
		done < <(_python_platform_candidates)
		candidates+=("$project_root/.venv/bin/python")
	fi

	# Resolve names in the caller's PATH, then probe imports where the wrapper
	# will launch. The subshell keeps the caller's working directory intact.
	if [[ "$mode" != version ]]; then
		cd -- "$project_root" || return 1
	fi
	local checked_candidates=("")
	for candidate in "${candidates[@]}"; do
		if [[ "$candidate" != /* ]]; then
			candidate="$caller_dir/$candidate"
		fi
		if [[ ! -f "$candidate" || ! -x "$candidate" ]]; then
			continue
		fi
		local checked_candidate
		for checked_candidate in "${checked_candidates[@]}"; do
			if [[ "$candidate" == "$checked_candidate" ]]; then
				continue 2
			fi
		done
		checked_candidates+=("$candidate")
		if ! "$candidate" -c "$version_check" >/dev/null 2>&1; then
			continue
		fi

		local missing_modules=()
		local module
		while IFS= read -r module; do
			if [[ -n "$module" ]] && ! "$candidate" -c "import $module" >/dev/null 2>&1; then
				missing_modules+=("$module")
			fi
		done < <(_python_required_modules "$mode")

		if (( ${#missing_modules[@]} > 0 )); then
			printf 'Skipping Python with missing %s dependencies: %s (%s)\n' \
				"$mode" "$candidate" "${missing_modules[*]}" >&2
			continue
		fi

		case "$mode" in
			runtime|test|quality)
				local requirements_error
				if ! requirements_error="$(_python_requirements_compatible "$candidate" "$mode" "$project_root" 2>&1)"; then
					requirements_error="${requirements_error//$'\n'/; }"
					printf 'Skipping Python with incompatible %s dependencies: %s (%s)\n' \
						"$mode" "$candidate" "${requirements_error:-requirements check failed}" >&2
					continue
				fi
				;;
		esac

		printf '%s\n' "$candidate"
		return 0
	done

	return 1
)
