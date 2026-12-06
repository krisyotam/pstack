#!/usr/bin/env bash
# Fetch in the caller's repository; never retry with a weaker transport policy.
set -u
[ "$#" -gt 0 ] || set -- main

fail() { echo "warn: origin fetch blocked: $1" >&2; exit 1; }
origin=$(git remote get-url origin 2>/dev/null) || fail "origin URL unavailable"

case "$origin" in
	ssh://*|git+ssh://*|ssh+git://*) transport=ssh ;;
	*://*|*::*) transport=other ;;
	/*|./*|../*) transport=local ;;
	*:*) transport=ssh ;;
	*) transport=local ;;
esac

if [ "$transport" = ssh ]; then
	# Do not replace an arbitrary wrapper or a different SSH implementation.
	if [ "${GIT_SSH_COMMAND+x}" ] || [ "${GIT_SSH+x}" ] ||
		git config --get core.sshCommand >/dev/null 2>&1; then
		fail "custom SSH command requires its own verified hybrid-only policy"
	fi
	variant=${GIT_SSH_VARIANT-$(git config --get ssh.variant 2>/dev/null || true)}
	case "$variant" in ''|ssh) ;; *) fail "non-OpenSSH variant requires a verified hybrid-only policy" ;; esac
	available=$(ssh -F /dev/null -Q kex 2>/dev/null) || fail "OpenSSH KEX capability query failed"
	groups=""
	for group in mlkem768x25519-sha256 sntrup761x25519-sha512 sntrup761x25519-sha512@openssh.com; do
		if printf '%s\n' "$available" | grep -Fxq "$group"; then
			groups="${groups:+$groups,}$group"
		fi
	done
	[ -n "$groups" ] || fail "OpenSSH has no supported PQ/hybrid KEX; upgrade the client"
	# CLI options override KEX defaults, while normal identity/host configuration stays intact.
	GIT_SSH_VARIANT=ssh GIT_SSH_COMMAND="ssh -oKexAlgorithms=$groups" \
		git fetch origin "$@" --quiet 2>/dev/null || fail "hybrid-only SSH fetch failed; check peer support, trust and access"
elif [[ "$origin" == https://* ]]; then
	# This version's http.c applies protocol.allow to libcurl's redirect allowlist.
	version=$(git version) || fail "Git version unavailable"
	if [[ ! "$version" =~ ^git\ version\ ([0-9]+)\.([0-9]+)\.([0-9]+) ]]; then
		fail "cannot establish Git HTTPS policy support"
	fi
	major=${BASH_REMATCH[1]}; minor=${BASH_REMATCH[2]}; patch=${BASH_REMATCH[3]}
	if (( major < 2 || (major == 2 && (minor < 56 || (minor == 56 && patch < 1))) )); then
		fail "HTTPS audit fetch requires Git 2.56.1+ for the verified TLS/redirect controls"
	fi
	echo "warn: Git HTTPS has no supported hybrid-group allowlist; TLS 1.3 alone is not PQ" >&2
	# Preserve HTTPS redirects and Git's credential/CA semantics. Block plaintext before connecting.
	GIT_SSL_VERSION=tlsv1.3 GIT_ALLOW_PROTOCOL=https \
		git -c http.sslVersion=tlsv1.3 -c protocol.allow=never -c protocol.https.allow=always \
		fetch origin "$@" --quiet 2>/dev/null || fail "TLS 1.3 HTTPS fetch failed; no plaintext redirect or weaker TLS retry"
else
	# Preserve deliberately configured local/HTTP/custom-helper behavior. It is not PQ protected.
	[ "$transport" = local ] || echo "warn: origin uses an unverified non-SSH/non-HTTPS transport" >&2
	git fetch origin "$@" --quiet 2>/dev/null || fail "fetch failed"
fi
