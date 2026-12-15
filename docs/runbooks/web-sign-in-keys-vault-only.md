# Move a node's web sign-in keys from an env file to the vault

A node that loads `WEBAUTH_SIGNING_KEY` (and `WEBAUTH_RETIRED_KEYS`, and the
legacy `SECRET_KEY`) from a plaintext env file breaks the vault rule, and it
also breaks rotation: an environment value pins the key, so a rotation in the
vault (`axi vault exposed webauth-signing-key`, or KEEP closing a reported leak)
never reaches the serving process. This runbook makes the vault the only source.
Nobody is signed out: the key does not change during the move.

No step here prints, pastes or commits a key. Values go from file to vault on
stdin, and are removed from the file afterwards.

**Applies to** a release with vault-backed sign-in keys (`axiom.webauth.rotation`).
**Spec:** `src/axiom/extensions/builtins/vault/docs/keep-skills.md`, section
"`vault.exposed` on the web sign-in key".

## 1. See where the node stands

```bash
axi vault list                     # names only: look for webauth-signing-key, webauth-retired-keys
axi vault where                    # which vault the CLI opens, and how each setting resolves
systemctl cat <serving-unit>       # find EnvironmentFile= lines; note the file path, not its contents
```

The serving process opens the same vault the CLI does for the account it runs
as (or for `AXI_STATE_DIR` if the unit sets it), with the settings
`axi vault where` reports. If the unit runs as a different account, either run
these steps as that account or point the unit at the right state directory
first.

## 2. Put the keys in the vault (skip what `vault list` already shows)

Read each value out of the env file straight into `vault set`, so it never
lands on a terminal, in shell history or in a process listing. With the env
file at `$ENVFILE` and run as the account that owns it:

```bash
grep -E '^WEBAUTH_SIGNING_KEY=' "$ENVFILE" | cut -d= -f2- | axi vault set webauth-signing-key
grep -E '^WEBAUTH_RETIRED_KEYS=' "$ENVFILE" | cut -d= -f2- | axi vault set webauth-retired-keys
```

A PEM stored in an env file usually has its newlines escaped (`\n`) or the
value quoted. Store the PEM as the PEM: if the file escapes newlines, decode
them in the same pipe (for example `| python3 -c 'import sys; sys.stdout.write(sys.stdin.read().strip().strip("\"").replace("\\n", "\n"))'`)
before `axi vault set`. Then confirm the vault holds what the node signs with,
without showing either value, by comparing key ids:

```bash
axi vault get webauth-signing-key          # metadata and fingerprint only
curl -s https://<node>/.well-known/jwks.json | python3 -m json.tool   # the kids the node serves now
```

After step 3 the served `kid` set must be unchanged; if it changes, the vault
holds a different key than the env file did, and every session would end.
Stop and compare before going on.

If `WEBAUTH_RETIRED_KEYS` is absent from the file, skip it; the first rotation
creates `webauth-retired-keys`. Retired keys written before this release carry
no retire-after time; the first rotation gives each one the rotation's window.

## 3. Remove the values from the env file, and restart through a deploy

1. Edit the env file and delete the `WEBAUTH_SIGNING_KEY=` and
   `WEBAUTH_RETIRED_KEYS=` lines (and `SECRET_KEY=` if `webauth-secret-key` is
   in the vault and the node no longer issues HS256 tokens). Leave every other
   line.
2. Restart the serving role the normal way (blue/green deploy), not by hand.
   The new slot reads the keys from the vault at start-up; a deployed process
   that cannot read the vault refuses to start, so a mistake shows up in the
   new slot while the old one is still serving.
3. Check the logs of the new slot for the warning
   `WEBAUTH_SIGNING_KEY is set in the environment and shadows webauth-signing-key`.
   If it is there, the value is still set somewhere (another `EnvironmentFile=`,
   a drop-in, the unit's `Environment=`): find it and remove it.
4. Check that the JWKS `kid` set matches step 2, and that an existing session
   still works.

## 4. Close the old copies

The env file was a plaintext copy of the key. Removing the line does not remove
it from backups or from host snapshots taken before. If the file was ever read
by anything you cannot account for, treat the key as exposed:

```bash
axi vault exposed webauth-signing-key --where env-file --detail "<path>, pre vault-only move"
```

That rotates in the vault, keeps existing sessions valid until the longest
sign-in lifetime has passed, and the serving process picks up the new key
within `WEBAUTH_KEY_RECHECK_SECONDS` (default 30) with no restart.

## Afterwards: rotating, or reporting a leak

- Rotate on purpose: `axi vault rotate webauth-signing-key` (add `--overlap
  <seconds>` to choose the window; the default is the longest sign-in
  lifetime configured).
- Report a leak: tell KEEP (`axi agents ask keep "webauth-signing-key appeared
  in <where>"`, or a peer message to KEEP). KEEP names the credential, runs
  `vault exposed` under its standing approval, and says when the old key
  retires. Never paste the value into the report; if it is pasted, KEEP never
  sees it.
