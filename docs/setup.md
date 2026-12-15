# Setting up your fork

The `ci` workflow needs nothing. The `run` workflow, the one that runs your own app, needs to know where
payloads come from.

## 1. A payload repository

Any git repository the runner can read over SSH. Make it private if the app is. It only ever holds
throwaway branches (`run/…`, deleted after each run) and the layers you push.

```sh
gh repo create you/payloads --private
```

## 2. A deploy key

A read-only key that gives the workflow access to that repository and nothing else.

```sh
ssh-keygen -t ed25519 -N "" -C "ios-runtime-wrks" -f ./payload-key
gh repo deploy-key add ./payload-key.pub -R you/payloads --title "ios-runtime-wrks"
```

## 3. Two secrets on the fork

```sh
gh secret set PAYLOAD_REPO -R you/ios-runtime-wrks --body "git@github.com:you/payloads.git"
gh secret set PAYLOAD_SSH_KEY -R you/ios-runtime-wrks < ./payload-key
rm ./payload-key ./payload-key.pub
```

## 4. A sealing key, if the screenshots are not for everyone

```sh
mkdir -p ~/.config/irw
python3 -m irw keygen ~/.config/irw/private.pem ./payload/recipient.pem
```

Add `"encrypt_to": "recipient.pem"` and `"quiet": true` to the manifest, and pass
`--key ~/.config/irw/private.pem` to `submit`.

## Which runner

`submit --runs-on <label>` picks the runner image, and with it the Xcode and simulators available.
`macos-latest` is the default. GitHub lists the labels in
[its documentation](https://docs.github.com/en/actions/how-tos/write-workflows/choose-where-workflows-run/choose-the-runner-for-a-job).

Some images are scarce. When no machine is free, a job sits in the queue, and GitHub itself has been seen to
cancel it after about fifteen minutes. `submit --queue-timeout <minutes>` (15 by default, 0 to leave it to
GitHub) cancels the run once a job has waited that long; a session already running is let finish first,
since its screenshots are worth keeping.

`submit` exits with:

| Code | Meaning |
|---|---|
| 0 | `passed`: every session ran and succeeded |
| 4 | `step-errors`: every screenshot is there, but some step failed a check |
| 1 | `incomplete`: a missing screenshot, a session that did not finish or did not run, or a run that failed before it had results |
| 3 | some session never got a machine. If another one ran, its results are in `--out`; `submit --session <name>` (or `--rerun <results>`) runs it again on its own, and `irw merge` puts it back with the others |

The status is the one in the merged `index.json` ([payload.md](payload.md#status-and-exit-code)). Results from a
runner older than 0.5.0 carry none, and `submit` goes by the run's conclusion: 0 on success, 1 otherwise.

## What ends up public

Keep in mind that the fork's Actions tab is public: run times, the names of the throwaway branches and the
log lines are visible to anyone. With `quiet` the log has timings and counts only. Pull requests from other
forks never see your secrets, and only people with write access to your fork can start `run`.
